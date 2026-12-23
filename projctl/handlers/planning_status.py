# pylint: disable=too-many-lines
# The record writers share _ValidationPass's parsers and the write path with `record` (C-2);
# splitting them out would export the module's private grammar to a second module.
"""Read, verify and record the planning tree's workflow state; git is the only subprocess.

`status` and `verify` write nothing; `record` replaces only the main checkout's progress file.
`record-status` replaces the nearest status.md, `record-overview` planning/<goal>/overview.md,
and `complete` both of those and planning/progress.md, each only when its bytes change.
"""

import datetime
import logging
import os
import re
import stat
import subprocess
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import (
    Any,
    Callable,
    Dict,
    Iterable,
    Iterator,
    List,
    NamedTuple,
    Optional,
    Sequence,
    Set,
    Tuple,
)

from ..exceptions import PlatformError
from ..utils.git_helpers import get_repo_root
from ..utils.planning_tree import (
    KIND_ISSUE,
    KIND_REJECTED,
    PLANNING_DIR,
    REJECT_DATE,
    REJECT_DIGIT_CAP,
    REJECT_NAME_SHAPE,
    REJECT_ZERO_ID,
    FileRecord,
    FolderRecord,
    UnlistableRecord,
    walk,
)

logger = logging.getLogger(__name__)

SCOPE_ACTIVE = "active"
SCOPE_ALL = "all"

REPORT_FIELDS = ("repo", "scope", "updated", "branch", "changed", "items")
ITEM_FIELDS = (
    "folder",
    "note",
    "phase",
    "design",
    "design_review",
    "code_review",
    "open_failures",
)

LEDGER_STATUSES = frozenset({"open", "covered", "waived", "out-of-scope"})
MARKER_WINDOW_LINES = 20
_STATUS_PREFIX = "**Status:**"
_LAST_UPDATED_PREFIX = "**Last Updated:**"
_FENCE_RE = re.compile(r"^(```|~~~)")
_SECTION_END_RE = re.compile(r"^#{1,2}(\s|$)")
_ENTRY_RE = re.compile(r"^- `(planning/[^`]*)`(.*)$")
_ACTIVE_HEADING = "## Active"
_RERUN = "projctl planning verify"
_HEAD_SEPARATOR = "— "
_INDENTED_MARKER = "- "
_KEY_SEPARATOR = ": "
_PROGRESS_FILE = "progress.md"
_STATUS_FILE = "status.md"
_OVERVIEW_FILE = "overview.md"
_TEMP_SUFFIX = ".record~"
_NOTES_PREFIX = "**Notes:**"
_WORK_ITEMS_HEADING = "## Work items"
_NEXT_HEADING = "## Next"
_FINISHED_HEADING = "## Recently merged"
_PHASE_HEADER = "Phase"
_NOTES_HEADER = "Notes"
_DELIMITER_CELL_RE = re.compile(r"^\s*:?-+:?\s*$")
_KEY_CELL_RE = re.compile(r"^`(planning/[^`]*/)`$")

OUTCOME_WRITTEN = "written"
OUTCOME_UNCHANGED = "unchanged"
OUTCOME_ABSENT = "absent"
RECORD_STATUS = "status"
RECORD_OVERVIEW = "overview"
RECORD_PROGRESS = "progress"

_ENTRY_FIX = "make it an entry, indent it under one, or move it out of the section"
_RENAME_FIX = (
    "rename it to a name with no leading digit, or inside issues/ to <N>-<slug> with N >= 1"
)
_DATE_FIX = (
    "rename it to a name with no leading digit, or move it under issues/ where no date guard "
    "applies; an issue id whose slug opens with a month, such as 2048-10-bit-color, "
    "collides with this guard"
)
_NOT_A_FILE_FIX = "remove the directory, then create the file"
_REJECTION_TEXT = {
    REJECT_ZERO_ID: ("folder id is 0, and issue ids start at 1", _RENAME_FIX),
    REJECT_DATE: ("folder name reads as a date, so it is not an issue folder", _DATE_FIX),
    REJECT_DIGIT_CAP: ("folder name opens with more than six digits", _RENAME_FIX),
    REJECT_NAME_SHAPE: ("folder name opens with a digit but is not <N>-<slug>", _RENAME_FIX),
}


@dataclass(frozen=True)
class Finding:
    """One malformed record: where it is, what is wrong and the fix to make."""

    rule: str
    path: str
    line: Optional[int]
    problem: str
    fix: str

    def render(self) -> str:
        """Return the one-line form printed for the caller."""
        location = self.path if self.line is None else f"{self.path}:{self.line}"
        return f"{location}: {self.problem} — {self.fix}"

    def _sort_key(self) -> Tuple[str, int, int]:
        return (self.path, self.line or 0, int(self.rule[1:]))


class PlanningRecordError(Exception):
    """Raised when the planning tree holds at least one malformed record."""

    def __init__(self, findings: List[Finding], *, candidate: bool = False) -> None:
        super().__init__(f"{len(findings)} malformed planning record(s)")
        self.findings = sorted(findings, key=Finding._sort_key)
        self.candidate = candidate

    def render(self) -> str:
        """Return every finding line followed by the count and the re-check command."""
        count = len(self.findings)
        noun = "record" if count == 1 else "records"
        closing = f"{count} malformed planning {noun} — fix each, then run: {_RERUN}"
        return "\n".join([finding.render() for finding in self.findings] + [closing])


@dataclass(frozen=True)
class StatusItem:
    """The validated state of one planning folder."""

    folder: str
    note: Optional[str]
    phase: Optional[str]
    design: Optional[str]
    design_review: Optional[str]
    code_review: Optional[str]
    open_failures: int

    def to_dict(self) -> Dict[str, Any]:
        """Return the item as a JSON-serializable dict."""
        return {
            "folder": self.folder,
            "note": self.note,
            "phase": self.phase,
            "design": self.design,
            "design_review": self.design_review,
            "code_review": self.code_review,
            "open_failures": self.open_failures,
        }

    def print_block(self) -> None:
        """Print the item as one human-readable block."""
        print(self.folder)
        print(
            f"  phase: {_shown(self.phase)} · design: {_shown(self.design)}"
            f" · design-review: {_shown(self.design_review)}"
            f" · code-review: {_shown(self.code_review)}"
            f" · open failures: {self.open_failures}"
        )
        note_lines = _shown(self.note).split("\n")
        print(f"  note: {note_lines[0]}")
        for extra in note_lines[1:]:
            print(f"        {extra}")


@dataclass(frozen=True)
class Validation:
    """What the validation pass read from a tree with no malformed record."""

    updated: str
    active: List[str]
    items: List[StatusItem]


@dataclass(frozen=True)
class StatusReport:
    """The workflow state of the in-flight work and the working tree it sits in."""

    repo: str
    scope: str
    updated: str
    branch: Optional[str]
    changed: List[str]
    items: List[StatusItem] = field(default_factory=list)

    def to_dict(self) -> Dict[str, Any]:
        """Return the report as a JSON-serializable dict."""
        return {
            "repo": self.repo,
            "scope": self.scope,
            "updated": self.updated,
            "branch": self.branch,
            "changed": list(self.changed),
            "items": [item.to_dict() for item in self.items],
        }

    def print_table(self) -> None:
        """Print the report as a compact human-readable table."""
        print(
            f"{self.repo} · {self.scope} · branch {_shown(self.branch)}"
            f" · progress updated {self.updated}"
        )
        print(f"changed: {', '.join(self.changed) if self.changed else 'none'}")
        for item in self.items:
            item.print_block()


def _shown(value: Optional[str]) -> str:
    return "none" if value is None else value


@dataclass(frozen=True)
class RecordResult:
    """What `record()` did: OUTCOME_WRITTEN (or would, under dry_run) or OUTCOME_UNCHANGED."""

    outcome: str
    folder: str
    key: str
    dry_run: bool


@dataclass(frozen=True)
class WriteResult:
    """One record a writer handled; `detail` is the file written or, for OUTCOME_ABSENT, the reason."""

    record: str
    outcome: str
    folder: str
    detail: str
    dry_run: bool

    def render(self) -> str:
        """Return the outcome line printed for the caller."""
        if self.outcome == OUTCOME_ABSENT:
            return f"{self.record}: {OUTCOME_ABSENT}: {self.folder}/ — {self.detail}"
        label = self.outcome
        if self.outcome == OUTCOME_WRITTEN and self.dry_run:
            label = "would write"
        return f"{self.record}: {label}: {self.folder}/ {self.detail}"


def complete_summary(results: Sequence[WriteResult]) -> str:
    """Return `complete`'s last line: `complete`, or `absent: <records>` naming every absent one."""
    absent = [result.record for result in results if result.outcome == OUTCOME_ABSENT]
    return f"{OUTCOME_ABSENT}: {', '.join(absent)}" if absent else "complete"


@dataclass
class _Entry:
    line: int
    path: str
    text: str
    continuation: List[str] = field(default_factory=list)
    last_line: int = 0

    def __post_init__(self) -> None:
        self.last_line = self.last_line or self.line


def _entry_note(entry: _Entry) -> str:
    head = [entry.text] if entry.text else []
    return "\n".join(head + entry.continuation)


@dataclass
class _Progress:
    updated: Optional[str] = None
    entries: List[_Entry] = field(default_factory=list)
    data: Optional[bytes] = None
    lines: List[str] = field(default_factory=list)
    updated_line: Optional[int] = None
    active_line: Optional[int] = None
    by_folder: Dict[str, _Entry] = field(default_factory=dict)


def _today() -> str:
    return datetime.date.today().isoformat()


class _Snapshot(NamedTuple):
    data: bytes
    mode: int


def _read_regular(path: Path) -> Optional[_Snapshot]:
    """Return a regular file's bytes and permission bits, or None for any other type; OSError propagates.
    The nonblocking open and fstat stop a FIFO swapped in after the pathname check from blocking."""
    if path.exists() and not path.is_file():
        return None
    descriptor = os.open(path, os.O_RDONLY | getattr(os, "O_NONBLOCK", 0))
    try:
        st_mode = os.fstat(descriptor).st_mode
    except OSError:
        os.close(descriptor)
        raise
    if not stat.S_ISREG(st_mode):
        os.close(descriptor)
        return None
    with os.fdopen(descriptor, "rb") as handle:
        return _Snapshot(handle.read(), stat.S_IMODE(st_mode))


def _is_symlink(path: Path) -> bool:
    try:
        return stat.S_ISLNK(os.lstat(path).st_mode)
    except FileNotFoundError:
        return False
    except OSError as err:
        raise PlatformError(f"cannot read {path}: {err.strerror or err}") from err


def _canonical_folder(root: Path, planning_real: Path, path: str) -> Tuple[Optional[str], str]:
    """Return (problem, "") when `path` names no folder strictly inside the planning directory.
    Else (None, folder), spelled from the resolved planning directory's name, as R5 keys it."""
    try:
        resolved = (root / path).resolve()
        is_dir = resolved.is_dir()
    except (OSError, RuntimeError):
        return f"path {path} cannot be resolved", ""
    if planning_real not in resolved.parents:
        return f"path {path} does not resolve to a folder inside planning/", ""
    if not is_dir:
        return f"path {path} is not an existing folder", ""
    return None, f"{PLANNING_DIR}/{resolved.relative_to(planning_real).as_posix()}"


def find_marker(text: str) -> Tuple[Optional[int], Optional[str]]:
    """Return (line, value) of the first `**Status:**` line within the first 20 lines.

    Reads the marker as the compaction gate does, `head -20 | grep -m 1`.
    """
    for number, line in enumerate(text.split("\n")[:MARKER_WINDOW_LINES], 1):
        if line.startswith(_STATUS_PREFIX):
            return number, line[len(_STATUS_PREFIX) :].strip()
    return None, None


Problem = Tuple[str, Optional[int], str, str]


def _ledger_entries(text: str, problems: List[Problem]) -> List[Tuple[int, str, List[str]]]:
    """Return (line, heading, status values) per entry; a heading inside a fence is R10."""
    entries: List[Tuple[int, str, List[str]]] = []
    fence = False
    for number, line in enumerate(text.split("\n"), 1):
        if _FENCE_RE.match(line):
            fence = not fence
        elif fence:
            if line.startswith("## "):
                problems.append(
                    (
                        "R10",
                        number,
                        "an entry heading sits inside a code fence",
                        "indent pasted output instead of fencing it",
                    )
                )
        elif line.startswith("## "):
            entries.append((number, line[3:], []))
        elif line.startswith(_STATUS_PREFIX) and entries:
            entries[-1][2].append(line[len(_STATUS_PREFIX) :].strip(" "))
    if fence:
        problems.append(("R10", None, "a code fence is never closed", "close the fence"))
    return entries


def _entry_problem(number: int, heading: str, values: List[str]) -> Optional[Problem]:
    fix = "give the entry one Status line valued open, covered, waived or out-of-scope"
    if not values:
        return ("R9", number, f'entry "{heading}" has no Status line', fix)
    if len(values) > 1:
        return ("R9", number, f'entry "{heading}" has {len(values)} Status lines', fix)
    if values[0] not in LEDGER_STATUSES:
        return ("R9", number, f'entry "{heading}" has unrecognized Status {values[0]!r}', fix)
    return None


def scan_ledger(text: str) -> Tuple[int, List[Problem]]:
    """Return (open entry count, problems); each problem is (rule, line, problem, fix)."""
    problems: List[Problem] = []
    entries = _ledger_entries(text, problems)
    if not entries:
        problems.append(
            ("R9", None, "the ledger records no entry", "add an entry, or delete an empty ledger")
        )
    for number, heading, values in entries:
        problem = _entry_problem(number, heading, values)
        if problem:
            problems.append(problem)
    open_count = sum(1 for _n, _h, values in entries if values == ["open"])
    return open_count, problems


def parse_porcelain_v2(output: str) -> Tuple[Optional[str], List[str]]:
    """Return (branch, changed paths) from `git status --porcelain=v2 --branch -z`.

    A detached HEAD gives a None branch and a rename lists only its new path.
    """
    branch: Optional[str] = None
    changed: List[str] = []
    fields = output.split("\0")
    index = 0
    while index < len(fields):
        record = fields[index]
        index += 1
        if record.startswith("# branch.head "):
            head = record[len("# branch.head ") :]
            branch = None if head == "(detached)" else head
        elif record.startswith("1 "):
            changed.append(record.split(" ", 8)[8])
        elif record.startswith("2 "):
            changed.append(record.split(" ", 9)[9])
            index += 1  # the rename's original path follows as its own field
        elif record.startswith("u "):
            changed.append(record.split(" ", 10)[10])
        elif record.startswith("? "):
            changed.append(record[2:])
    return branch, changed


def _status_walk(planning: Path, directory: Path) -> Iterator[Path]:
    """Yield each status.md path from `directory` up to, not including, `planning`."""
    current = directory
    while current != planning:
        yield current / _STATUS_FILE
        current = current.parent


class _Section(NamedTuple):
    heading: int
    end: int


def _find_section(lines: List[str], is_heading: Callable[[str], bool]) -> Optional[_Section]:
    """Return the first heading outside fences that `is_heading` accepts and the line ending its section."""
    fence = False
    heading: Optional[int] = None
    for number, line in enumerate(lines, 1):
        if _FENCE_RE.match(line):
            fence = not fence
        elif fence:
            continue
        elif heading is None:
            if is_heading(line):
                heading = number
        elif _SECTION_END_RE.match(line):
            return _Section(heading, number)
    return None if heading is None else _Section(heading, len(lines) + 1)


def _heading_reads(heading: str) -> Callable[[str], bool]:
    return lambda line: line.rstrip() == heading


def _is_finished_heading(line: str) -> bool:
    return line.strip().casefold() == _FINISHED_HEADING.casefold()


class _KeyedLine(NamedTuple):
    line: int
    key: str
    last_line: int


def _keyed_lines(lines: List[str], section: _Section) -> List[_KeyedLine]:
    """Return the section's keyed lines, each spanning the indented lines below it, as an entry does."""
    keyed: List[_KeyedLine] = []
    owner: Optional[int] = None
    fence = False
    for number in range(section.heading + 1, section.end):
        line = lines[number - 1]
        if _FENCE_RE.match(line):
            fence = not fence
            owner = None
        elif fence or not line.strip():
            continue
        elif line[0] in " \t":
            if owner is not None:
                keyed[owner] = keyed[owner]._replace(last_line=number)
        else:
            match = _ENTRY_RE.match(_split_cr(line)[0])
            owner = None
            if match and match.group(1).endswith("/"):
                keyed.append(_KeyedLine(number, match.group(1), number))
                owner = len(keyed) - 1
    return keyed


def _duplicates(keys: Iterable[Tuple[int, str]]) -> List[Tuple[str, int, int]]:
    """Return (key, first line, later line) for every repeat of a key, in input order."""
    first: Dict[str, int] = {}
    repeats: List[Tuple[str, int, int]] = []
    for line, key in keys:
        if key in first:
            repeats.append((key, first[key], line))
        else:
            first[key] = line
    return repeats


def _table_cells(content: str) -> List[Tuple[int, int]]:
    """Return each cell's span between unescaped pipes of a row opening with `|`; a blank tail is no cell."""
    spans: List[Tuple[int, int]] = []
    start = index = 1
    while index < len(content):
        if content[index] == "\\":
            index += 2
            continue
        if content[index] == "|":
            spans.append((start, index))
            start = index + 1
        index += 1
    if content[start:].strip():
        spans.append((start, len(content)))
    return spans


class _Row(NamedTuple):
    line: int
    content: str
    cells: List[Tuple[int, int]]

    def text(self, index: int) -> str:
        start, end = self.cells[index]
        return self.content[start:end].strip()

    def keys(self) -> List[str]:
        found = {_KEY_CELL_RE.match(self.text(index)) for index in range(len(self.cells))}
        return sorted(match.group(1) for match in found if match)


class _Table(NamedTuple):
    header: List[str]
    rows: List[_Row]


def _table_runs(lines: List[str]) -> Iterator[List[_Row]]:
    """Yield each run of consecutive `|` lines outside fences, as rows."""
    run: List[_Row] = []
    fence = False
    for number, line in enumerate(lines, 1):
        content = _split_cr(line)[0]
        if not _FENCE_RE.match(line) and not fence and content.startswith("|"):
            run.append(_Row(number, content, _table_cells(content)))
            continue
        if run:
            yield run
            run = []
        if _FENCE_RE.match(line):
            fence = not fence
    if run:
        yield run


def _tables(lines: List[str]) -> List[_Table]:
    """Return every table: a run whose second line is a delimiter row of dashes, optionally colon-anchored."""
    tables: List[_Table] = []
    for run in _table_runs(lines):
        if len(run) < 2 or not run[1].cells:
            continue
        delimiter = run[1]
        if all(_DELIMITER_CELL_RE.match(delimiter.content[s:e]) for s, e in delimiter.cells):
            header = [run[0].text(index) for index in range(len(run[0].cells))]
            tables.append(_Table(header, run[2:]))
    return tables


def _keyed_rows(lines: List[str]) -> Iterator[Tuple[_Table, _Row, str]]:
    for table in _tables(lines):
        for row in table.rows:
            for key in row.keys():
                yield table, row, key


def _run_git(args: List[str], cwd: Path) -> str:
    try:
        result = subprocess.run(
            ["git", *args],
            cwd=cwd,
            check=False,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="backslashreplace",
        )
    except FileNotFoundError as err:
        raise PlatformError(
            "git executable not found on PATH — 'projctl planning' needs git."
        ) from err
    if result.returncode != 0:
        detail = result.stderr.strip() or f"exit code {result.returncode}"
        raise PlatformError(f"git status failed: {detail}")
    return result.stdout


class _PassInputs(NamedTuple):
    candidates: Dict[Path, str]
    targets: Tuple[Path, ...]


class _ValidationPass:  # pylint: disable=too-few-public-methods  # one-shot pass object, run() is its only entry
    """One read of the planning tree that collects every malformed record it can reach.

    A writer's target files are checked by R11 and R12 only; R8 reaches a status.md only from a validated folder.
    """

    def __init__(
        self,
        root: Path,
        progress_text: Optional[str] = None,
        *,
        candidates: Optional[Dict[Path, str]] = None,
        targets: Sequence[Path] = (),
    ) -> None:
        """Validate under `root`; a candidate text stands in for its file, and each target file is also read."""
        self._root = root
        stand_ins = dict(candidates or {})
        if progress_text is not None:
            stand_ins[self._planning / _PROGRESS_FILE] = progress_text
        self._inputs = _PassInputs(stand_ins, tuple(targets))
        self._findings: List[Finding] = []
        self._status_files: Dict[Path, Tuple[bool, Optional[str]]] = {}
        self._seen: Set[Path] = set()
        self.progress = _Progress()
        self.snapshots: Dict[Path, _Snapshot] = {}

    @property
    def _planning(self) -> Path:
        return self._root / PLANNING_DIR

    def run(self) -> Validation:
        """Validate the tree; raise PlanningRecordError when any record is malformed."""
        self._require_planning_dir()
        logger.debug("planning root: %s", self._planning)
        progress = self._read_progress()
        self.progress = progress
        issue_folders = self._classify_folders(progress)
        named = {folder: _entry_note(entry) for folder, entry in progress.by_folder.items()}
        folders = {**{path: None for path in issue_folders}, **named}
        items = [self._build_item(path, note) for path, note in sorted(folders.items())]
        self._read_overviews(folders)
        self._read_targets()
        if self._findings:
            raise PlanningRecordError(self._findings, candidate=bool(self._inputs.candidates))
        active = list(named)
        return Validation(updated=progress.updated or "", active=active, items=items)

    def _read_overviews(self, folders: Iterable[str]) -> None:
        goals = sorted({folder.split("/")[1] for folder in folders})
        for goal in goals:
            path = self._planning / goal / _OVERVIEW_FILE
            if path not in self._seen:
                self._check_overview(path)

    def _read_targets(self) -> None:
        for path in self._inputs.targets:
            if path in self._seen:
                continue
            if path.name == _OVERVIEW_FILE:
                self._check_overview(path)
                continue
            text = self._read(path, "R12")
            if text is not None:
                self._check_rows(path, text)

    def _check_overview(self, path: Path) -> None:
        text = self._read(path, "R12")
        if text is None:
            return
        lines = text.split("\n")
        section = _find_section(lines, _heading_reads(_WORK_ITEMS_HEADING))
        if section is not None:
            self._check_keyed_lines(path, lines, section, f"under {_WORK_ITEMS_HEADING}")

    def _check_keyed_lines(
        self, path: Path, lines: List[str], section: _Section, where: str
    ) -> None:
        keyed = ((line.line, line.key) for line in _keyed_lines(lines, section))
        for key, first, later in _duplicates(keyed):
            self._add(
                "R12", path, later, f"`{key}` also heads line {first} {where}", fix="keep one line"
            )

    def _check_rows(self, path: Path, text: str) -> None:
        keyed = ((row.line, key) for _table, row, key in _keyed_rows(text.split("\n")))
        for key, first, later in _duplicates(keyed):
            self._add(
                "R12",
                path,
                later,
                f"`{key}` also fills the row on line {first}",
                fix="keep the key in one row",
            )

    def _require_planning_dir(self) -> None:
        try:
            exists = self._planning.is_dir()
        except OSError as err:
            raise PlatformError(f"cannot read {self._planning}: {err.strerror or err}") from err
        if not exists:
            raise PlatformError(f"planning directory not found: {self._planning}")

    def _add(self, rule: str, path: Path, line: Optional[int], problem: str, *, fix: str) -> None:
        self._findings.append(Finding(rule, self._rel(path), line, problem, fix))

    def _rel(self, path: Path) -> str:
        return path.relative_to(self._root).as_posix()

    def _read(self, path: Path, rule: str) -> Optional[str]:
        """Return the file decoded, or None when absent, not UTF-8 (R11) or not a regular file (`rule`)."""
        self._seen.add(path)
        if path in self._inputs.candidates:
            return self._inputs.candidates[path]
        try:
            snapshot = _read_regular(path)
        except (FileNotFoundError, NotADirectoryError):
            return None
        except OSError as err:
            raise PlatformError(f"cannot read {path}: {err.strerror or err}") from err
        if snapshot is None:
            self._add(rule, path, None, "is not a regular file", fix=_NOT_A_FILE_FIX)
            return None
        data = snapshot.data
        self.snapshots[path] = snapshot
        logger.debug("read %s", path)
        if rule == "R1":
            self.progress.data = data
        try:
            return data.decode("utf-8")
        except UnicodeDecodeError as err:
            line = data[: err.start].count(b"\n") + 1
            self._add("R11", path, line, "the file is not valid UTF-8", fix="re-save it as UTF-8")
            return None

    def _read_progress(self) -> _Progress:
        path = self._planning / _PROGRESS_FILE
        progress = self.progress
        text = self._read(path, "R1")
        if text is None:
            if not path.exists():
                self._add(
                    "R1",
                    path,
                    None,
                    "the file does not exist",
                    fix="create it with a **Last Updated:** line and a ## Active section",
                )
            return progress
        lines = text.split("\n")
        progress.lines = lines
        updated_lines, active_lines, near_lines, fence_open = self._index_progress(lines)
        if fence_open:
            self._add("R10", path, None, "a code fence is never closed", fix="close the fence")
        self._check_updated(path, lines, updated_lines, progress)
        self._check_active_heading(path, active_lines, near_lines, progress)
        if progress.active_line is not None:
            self._read_active_entries(path, lines, progress.active_line, progress)
        finished = _find_section(lines, _is_finished_heading)
        if finished is not None:
            self._check_keyed_lines(path, lines, finished, "of the finished list")
        return progress

    @staticmethod
    def _index_progress(lines: List[str]) -> Tuple[List[int], List[int], List[int], bool]:
        updated: List[int] = []
        active: List[int] = []
        near: List[int] = []
        fence = False
        for number, line in enumerate(lines, 1):
            if _FENCE_RE.match(line):
                fence = not fence
            elif fence:
                continue
            elif line.startswith(_LAST_UPDATED_PREFIX):
                updated.append(number)
            elif line.startswith(_ACTIVE_HEADING):
                near.append(number)
                if line.rstrip() == _ACTIVE_HEADING:
                    active.append(number)
        return updated, active, near, fence

    def _check_updated(
        self, path: Path, lines: List[str], updated_lines: List[int], progress: _Progress
    ) -> None:
        keep = "keep one line holding the date"
        if not updated_lines:
            self._add("R2", path, None, 'no "**Last Updated:**" line', fix=keep)
            return
        if len(updated_lines) > 1:
            where = ", ".join(str(number) for number in updated_lines)
            self._add("R2", path, None, f'"**Last Updated:**" appears on lines {where}', fix=keep)
            return
        value = lines[updated_lines[0] - 1][len(_LAST_UPDATED_PREFIX) :].strip()
        if not value:
            self._add("R2", path, updated_lines[0], '"**Last Updated:**" has no value', fix=keep)
            return
        progress.updated = value
        progress.updated_line = updated_lines[0]

    def _check_active_heading(
        self, path: Path, active_lines: List[int], near_lines: List[int], progress: _Progress
    ) -> None:
        if len(active_lines) == 1:
            progress.active_line = active_lines[0]
            return
        fix = 'merge the in-flight headings into one "## Active"'
        where = ", ".join(str(number) for number in near_lines)
        if not active_lines:
            problem = 'no line reads "## Active"'
            if near_lines:
                problem += f' (lines {where} open with "## Active")'
        else:
            problem = f'{len(active_lines)} lines read "## Active" (lines {where})'
        self._add("R3", path, None, problem, fix=fix)

    def _read_active_entries(
        self, path: Path, lines: List[str], heading: int, progress: _Progress
    ) -> None:
        fence = False
        for number in range(heading + 1, len(lines) + 1):
            line = lines[number - 1]
            if _FENCE_RE.match(line):
                if not fence:
                    self._not_an_entry(path, number)
                fence = not fence
                continue
            if fence:
                continue
            if _SECTION_END_RE.match(line):
                break
            if not line.strip():
                continue
            match = _ENTRY_RE.match(line)
            if match:
                progress.entries.append(_Entry(number, match.group(1), match.group(2).strip()))
            elif line[0] in " \t" and progress.entries:
                progress.entries[-1].continuation.append(line.strip())
                progress.entries[-1].last_line = number
            else:
                self._not_an_entry(path, number)

    def _not_an_entry(self, path: Path, number: int) -> None:
        self._add(
            "R4",
            path,
            number,
            "not an entry (- `planning/<path>` — text) nor an indented line below one",
            fix=_ENTRY_FIX,
        )

    def _classify_folders(self, progress: _Progress) -> List[str]:
        """Resolve the Active entries into `progress.by_folder`; return the walker's issue folders."""
        issue_folders: List[str] = []
        for record in walk(self._root):
            if isinstance(record, UnlistableRecord):
                raise PlatformError(f"cannot list {self._root / record.path}: {record.error}")
            if isinstance(record, FolderRecord):
                if record.kind == KIND_ISSUE:
                    issue_folders.append(record.path)
                elif record.kind == KIND_REJECTED and record.reason:
                    problem, fix = _REJECTION_TEXT[record.reason]
                    self._add("R6", self._root / record.path, None, problem, fix=fix)
            elif not isinstance(record, FileRecord):  # pragma: no cover - exhaustive guard
                raise TypeError(record)
        self._resolve_entries(progress)
        return issue_folders

    def _resolve_entries(self, progress: _Progress) -> None:
        planning_real = self._planning.resolve()
        first_line: Dict[str, int] = {}
        for entry in progress.entries:
            problem, folder = self._entry_problem(entry, planning_real, first_line)
            if problem is not None:
                self._add(
                    "R5",
                    self._planning / _PROGRESS_FILE,
                    entry.line,
                    problem,
                    fix="correct the path or remove the entry",
                )
                continue
            first_line[folder] = entry.line
            progress.by_folder[folder] = entry

    def _entry_problem(
        self, entry: _Entry, planning_real: Path, first_line: Dict[str, int]
    ) -> Tuple[Optional[str], str]:
        """Return (problem, "") for a bad entry, else (None, the folder it resolves to)."""
        problem, folder = _canonical_folder(self._root, planning_real, entry.path)
        if problem is not None:
            return problem, ""
        if folder in first_line:
            line = first_line[folder]
            return f"path {entry.path} names the folder the entry on line {line} names", ""
        return None, folder

    def _build_item(self, folder: str, note: Optional[str]) -> StatusItem:
        directory = self._root / folder
        logger.debug("validating folder %s", folder)
        design = self._marker(directory / "design.md")
        design_review = self._marker(directory / "design-review.md")
        code_review = self._marker(directory / "code-review.md")
        return StatusItem(
            folder=folder,
            note=note,
            phase=self._phase(directory),
            design=design,
            design_review=design_review,
            code_review=code_review,
            open_failures=self._open_failures(directory / "observed-failures.md"),
        )

    def _marker(self, path: Path) -> Optional[str]:
        """Return a header file's `**Status:**` value; None when absent (R7 otherwise)."""
        text = self._read(path, "R7")
        if text is None:
            return None
        return self._marker_value(path, text, "R7", "add the header line")

    def _marker_value(self, path: Path, text: str, rule: str, fix: str) -> Optional[str]:
        line, value = find_marker(text)
        if line is None:
            self._add(
                rule, path, None, f'no "{_STATUS_PREFIX}" line within the first 20 lines', fix=fix
            )
            return None
        if not value:
            self._add(rule, path, line, f'"{_STATUS_PREFIX}" has no value', fix=fix)
            return None
        return value

    def _phase(self, directory: Path) -> Optional[str]:
        """Validate every status file from `directory` up to the goal folder; return the nearest."""
        phase: Optional[str] = None
        found = False
        for path in _status_walk(self._planning, directory):
            exists, value = self._status_file(path)
            if exists and not found:
                found = True
                phase = value
        return phase

    def _status_file(self, path: Path) -> Tuple[bool, Optional[str]]:
        if path not in self._status_files:
            text = self._read(path, "R8")
            if text is None:
                self._status_files[path] = (self._exists(path), None)
            else:
                value = self._marker_value(
                    path, text, "R8", "add the line, or rename **State:** to **Status:**"
                )
                self._check_rows(path, text)
                self._status_files[path] = (True, value)
        return self._status_files[path]

    @staticmethod
    def _exists(path: Path) -> bool:
        try:
            return path.is_file()
        except OSError:
            return False

    def _open_failures(self, path: Path) -> int:
        text = self._read(path, "R9")
        if text is None:
            return 0
        open_count, problems = scan_ledger(text)
        for rule, line, problem, fix in problems:
            self._add(rule, path, line, problem, fix=fix)
        return open_count


def _value_problem(name: str, value: str) -> Optional[str]:
    if not value:
        return f"{name} is empty"
    if "\n" in value or "\r" in value:
        return f"{name} holds a line break"
    try:
        value.encode("utf-8")
    except UnicodeEncodeError:
        return f"{name} is not valid UTF-8"
    return None


def _folder_problem(folder: str) -> Optional[str]:
    if not folder.startswith(f"{PLANNING_DIR}/"):
        return f"folder {folder!r} does not start with {PLANNING_DIR}/"
    if "`" in folder:
        return f"folder {folder!r} holds a backtick"
    return _value_problem(f"folder {folder!r}", folder)


def _input_problem(folder: str, key: str, text: str) -> Optional[str]:
    if key and _KEY_SEPARATOR in key:
        return f"key {key!r} holds {_KEY_SEPARATOR!r}"
    return _folder_problem(folder) or _value_problem("key", key) or _value_problem("text", text)


def _split_cr(line: str) -> Tuple[str, str]:
    return (line[:-1], "\r") if line.endswith("\r") else (line, "")


def _line_parts(content: str, head: bool) -> Tuple[str, str]:
    """Return (prefix, body) of an entry line sans line ending; prefix + body re-splits the same.
    A head's prefix: backticked path, whitespace, separator; an indented line's: indent, marker."""
    if head:
        close = content.index("`", 3) + 1
        rest = content[close:]
        stripped = rest.lstrip()
        width = close + len(rest) - len(stripped)
        if stripped.startswith(_HEAD_SEPARATOR):
            width += len(_HEAD_SEPARATOR)
        return content[:width], content[width:]
    stripped = content.lstrip(" \t")
    width = len(content) - len(stripped)
    if stripped.startswith(_INDENTED_MARKER):
        width += len(_INDENTED_MARKER)
    return content[:width], content[width:]


def _key_of(body: str) -> Optional[str]:
    return body.split(_KEY_SEPARATOR, 1)[0] if _KEY_SEPARATOR in body else None


def _line_key(line: str, head: bool) -> Optional[str]:
    return _key_of(_line_parts(_split_cr(line)[0], head)[1])


def _rewrite(line: str, head: bool, body: str) -> str:
    content, cr = _split_cr(line)
    return _line_parts(content, head)[0] + body + cr


def _insert_after(lines: List[str], after: int, content: str) -> int:
    """Insert `content` below line `after` (1-based), taking the ending above; return its index."""
    if after < len(lines):
        lines.insert(after, content + _split_cr(lines[after - 1])[1])
        return after
    cr = _split_cr(lines[after - 2])[1] if after >= 2 else ""
    lines[after - 1] += cr
    lines.append(content)
    return after


def _edit(progress: _Progress, folder: str, key: str, text: str) -> Tuple[List[str], Optional[int]]:
    """Return the edited lines and the 0-based index of an inserted line, if one was inserted."""
    lines = list(progress.lines)
    body = f"{key}{_KEY_SEPARATOR}{text}"
    entry = progress.by_folder.get(folder)
    if entry is None:
        after = progress.entries[-1].last_line if progress.entries else progress.active_line
        assert after is not None  # a valid tree has exactly one Active heading
        logger.debug("no entry for %s; inserting one after line %d", folder, after)
        return lines, _insert_after(lines, after, f"- `{folder}/` {_HEAD_SEPARATOR}{body}")
    logger.debug("entry for %s spans lines %d-%d", folder, entry.line, entry.last_line)
    carriers = [
        number
        for number in range(entry.line, entry.last_line + 1)
        if lines[number - 1].strip() and _line_key(lines[number - 1], number == entry.line) == key
    ]
    if len(carriers) > 1:
        where = ", ".join(str(number) for number in carriers)
        raise PlatformError(f"lines {where} carry {key}; keep one, then rerun")
    if carriers:
        number = carriers[0]
        logger.debug("replacing line %d", number)
        lines[number - 1] = _rewrite(lines[number - 1], number == entry.line, body)
        return lines, None
    logger.debug("inserting after line %d", entry.last_line)
    return lines, _insert_after(lines, entry.last_line, f"  {_INDENTED_MARKER}{body}")


def _set_updated(lines: List[str], number: int, today: str) -> None:
    cr = _split_cr(lines[number - 1])[1]
    lines[number - 1] = f"{_LAST_UPDATED_PREFIX} {today}{cr}"


def _cell_values_problem(phase: Optional[str], notes: Optional[str]) -> Optional[str]:
    for name, value in (("phase", phase), ("notes", notes)):
        if value is None:
            continue
        if "|" in value:
            return f"{name} holds '|'"
        problem = _value_problem(name, value)
        if problem:
            return problem
    if phase is not None and not phase.strip():
        return "phase is blank"
    return None


def _keyed_line_text(folder: str, text: str) -> str:
    return f"- `{folder}/` {_HEAD_SEPARATOR}{text}"


class _Op(NamedTuple):
    """One line edit at 0-based index `at`: remove lines, replace one keeping its ending, or insert below."""

    at: int
    removed: int = 0
    replacement: Optional[str] = None
    inserted: Tuple[str, ...] = ()


def _apply(lines: List[str], ops: Sequence[_Op]) -> None:
    """Apply `ops`, located on the same lines, bottom-up so no edit moves one above it."""
    for op in sorted(ops, key=lambda o: (o.at, not o.inserted), reverse=True):
        if op.replacement is not None:
            lines[op.at] = op.replacement + _split_cr(lines[op.at])[1]
        del lines[op.at : op.at + op.removed]
        for offset, content in enumerate(op.inserted):
            _insert_after(lines, op.at + offset, content)


def _shifted(ops: Sequence[_Op], index: int) -> int:
    """Return where line `index` lands after `ops`, none of which touches it."""
    added = sum(len(op.inserted) for op in ops if op.at <= index)
    removed = sum(op.removed for op in ops if op.at + op.removed <= index and op.removed)
    return index + added - removed


def _keyed_line_op(
    lines: List[str], section: _Section, key: str, desired: str, record: str
) -> Optional[_Op]:
    """Replace the section's line keyed by `key` with `desired`, or put `desired` at the section's top."""
    for keyed in _keyed_lines(lines, section):
        if keyed.key == key:
            if _split_cr(lines[keyed.line - 1])[0] == desired:
                return None
            logger.debug("%s: replacing line %d", record, keyed.line)
            return _Op(keyed.line - 1, replacement=desired)
    body = range(section.heading + 1, section.end)
    first = next((number for number in body if lines[number - 1].strip()), None)
    if first is None:
        logger.debug("%s: inserting below line %d", record, section.heading)
        return _Op(section.heading, inserted=(desired,))
    logger.debug("%s: inserting above line %d", record, first)
    return _Op(first - 1, inserted=(desired,))


def _field_edit(
    text: str, rel: str, phase: Optional[str], notes: Optional[str]
) -> Tuple[Optional[str], str]:
    """Edit an in-folder status file's `**Status:**` line and the `**Notes:**` line directly below it."""
    number, value = find_marker(text)
    if number is None:
        return None, f"{rel}: no {_STATUS_PREFIX} line in the first {MARKER_WINDOW_LINES} lines"
    logger.debug("status: %s on line %d of %s", _STATUS_PREFIX, number, rel)
    lines = text.split("\n")
    if phase is not None and value != phase:
        lines[number - 1] = f"{_STATUS_PREFIX} {phase}{_split_cr(lines[number - 1])[1]}"
    if notes is not None:
        below = lines[number] if number < len(lines) else ""
        if below.startswith(_NOTES_PREFIX):
            if below[len(_NOTES_PREFIX) :].strip() != notes:
                lines[number] = f"{_NOTES_PREFIX} {notes}{_split_cr(below)[1]}"
        else:
            logger.debug("status: inserting %s below line %d", _NOTES_PREFIX, number)
            _insert_after(lines, number, f"{_NOTES_PREFIX} {notes}")
    return "\n".join(lines), ""


def _row_edit(
    text: str, rel: str, key: str, phase: Optional[str], notes: Optional[str]
) -> Tuple[Optional[str], str]:
    """Edit the Phase and Notes cells of the row keyed by `key`."""
    lines = text.split("\n")
    match = next(((t, r) for t, r, k in _keyed_rows(lines) if k == key), None)
    if match is None:
        return None, f"{rel}: no row is keyed by the folder"
    table, row = match
    logger.debug("status: keyed row on line %d of %s", row.line, rel)
    headers = (_PHASE_HEADER, _NOTES_HEADER)
    if any(name not in table.header for name in headers):
        return None, f"{rel}: the keyed row has no Phase or Notes cell"
    columns = [table.header.index(name) for name in headers]
    if max(columns) >= len(row.cells):
        return None, f"{rel}: the keyed row has no Phase or Notes cell"
    content = row.content
    # Right to left, so an edit leaves the spans of the cells before it valid.
    for index, value in sorted(zip(columns, (phase, notes)), reverse=True):
        if value is not None and row.text(index) != value:
            start, end = row.cells[index]
            content = f"{content[:start]} {value} {content[end:]}"
    lines[row.line - 1] = content + _split_cr(lines[row.line - 1])[1]
    return "\n".join(lines), ""


def _append_section(text: str, heading: str, line: str) -> str:
    """Append a blank line (none after a blank last line), `heading`, a blank line and `line`."""
    if not text:
        return f"{heading}\n\n{line}\n"
    lines = text.split("\n")
    terminated = text.endswith("\n")
    last = lines[-2] if terminated else lines[-1]
    eol = "\r\n" if len(lines) >= 2 and lines[-2].endswith("\r") else "\n"
    gap = eol if last.strip() else ""
    block = f"{heading}{eol}{eol}{line}"
    return text + gap + block + eol if terminated else text + eol + gap + block


def _overview_edit(text: str, folder: str, item_text: str) -> str:
    """Put the folder's keyed line under `## Work items`, adding the section at the end when absent."""
    lines = text.split("\n")
    desired = _keyed_line_text(folder, item_text)
    section = _find_section(lines, _heading_reads(_WORK_ITEMS_HEADING))
    if section is None:
        logger.debug("overview: appending a %s section", _WORK_ITEMS_HEADING)
        return _append_section(text, _WORK_ITEMS_HEADING, desired)
    op = _keyed_line_op(lines, section, f"{folder}/", desired, RECORD_OVERVIEW)
    _apply(lines, [op] if op else [])
    return "\n".join(lines)


def _completion_ops(progress: _Progress, folder: str, text: str) -> List[_Op]:
    """Locate the removals of the Active entry and the em-dash-headed Next bullets, and the finished line's edit."""
    lines = progress.lines
    key = f"{folder}/"
    ops: List[_Op] = []
    entry = progress.by_folder.get(folder)
    if entry is not None:
        logger.debug("progress: removing lines %d-%d", entry.line, entry.last_line)
        ops.append(_Op(entry.line - 1, removed=entry.last_line - entry.line + 1))
    upcoming = _find_section(lines, _heading_reads(_NEXT_HEADING))
    head = _keyed_line_text(folder, "")
    for bullet in _keyed_lines(lines, upcoming) if upcoming else []:
        if lines[bullet.line - 1].startswith(head):
            logger.debug("progress: removing lines %d-%d", bullet.line, bullet.last_line)
            ops.append(_Op(bullet.line - 1, removed=bullet.last_line - bullet.line + 1))
    desired = _keyed_line_text(folder, text)
    finished = _find_section(lines, _is_finished_heading)
    if finished is not None:
        op = _keyed_line_op(lines, finished, key, desired, RECORD_PROGRESS)
        return ops + ([op] if op else [])
    remaining = [other for other in progress.entries if other is not entry]
    anchor = remaining[-1].last_line if remaining else progress.active_line
    assert anchor is not None  # a valid tree has exactly one Active heading
    logger.debug("progress: adding %s after line %d", _FINISHED_HEADING, anchor)
    return ops + [_Op(anchor, inserted=("", _FINISHED_HEADING, "", desired))]


def _completion_edit(progress: _Progress, folder: str, text: str, today: str) -> str:
    """Return progress.md with the folder's completion applied and, when it changed, today's date."""
    lines = list(progress.lines)
    ops = _completion_ops(progress, folder, text)
    _apply(lines, ops)
    if lines != progress.lines:
        assert progress.updated_line is not None  # the disk pass raised R2 otherwise
        _set_updated(lines, _shifted(ops, progress.updated_line - 1) + 1, today)
    return "\n".join(lines)


class _Plan(NamedTuple):
    record: str
    path: Optional[Path]
    absent: str


def _with_replaced(message: str, replaced: List[str]) -> str:
    if replaced:
        return f"{message}; already replaced: {', '.join(replaced)}; rerun"
    return f"{message}; rerun"


def _reread(path: Path) -> Optional[_Snapshot]:
    """Re-read the progress file with the first read's checks; None when it is no longer that file."""
    if _is_symlink(path):
        return None
    try:
        return _read_regular(path)
    except FileNotFoundError:
        return None
    except OSError as err:
        raise PlatformError(f"cannot read {path}: {err.strerror or err}") from err


def _discard(path: str) -> None:
    try:
        os.unlink(path)
    except FileNotFoundError:
        pass


def _replace_file(path: Path, text: str, mode: int) -> None:
    """Swap `text` in for `path` atomically, with `mode`; leave no temporary file on failure."""
    try:
        descriptor, temp = tempfile.mkstemp(
            prefix=f".{path.name}.", suffix=_TEMP_SUFFIX, dir=path.parent
        )
    except OSError as err:
        raise PlatformError(f"cannot write {path}: {err.strerror or err}") from err
    try:
        with os.fdopen(descriptor, "wb") as handle:
            os.fchmod(handle.fileno(), mode)
            handle.write(text.encode("utf-8"))
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temp, path)
    except (OSError, ValueError) as err:
        _discard(temp)
        raise PlatformError(f"cannot write {path}: {err}") from err


def _refuse(problem: Optional[str]) -> None:
    if problem:
        raise PlatformError(problem)


def _rel(root: Path, path: Path) -> str:
    return path.relative_to(root).as_posix()


def _resolve_folder(root: Path, folder: str) -> str:
    """Return `folder`'s canonical spelling, as R5 keys it; PlatformError when it names no planning folder."""
    problem, canonical = _canonical_folder(root, (root / PLANNING_DIR).resolve(), folder)
    _refuse(problem)
    problem = _folder_problem(canonical)
    if problem:
        raise PlatformError(f"resolved {problem}")
    return canonical


def _plan_records(
    root: Path, canonical: str, status: bool, overview: bool, finished: Optional[str]
) -> List[_Plan]:
    """Locate each record's file in write order; a symlinked one is refused before any read."""
    planning = root / PLANNING_DIR
    plans: List[_Plan] = []
    if status:
        steps = _status_walk(planning, root / canonical)
        path = next((step for step in steps if os.path.lexists(step)), None)
        plans.append(_Plan(RECORD_STATUS, path, "no status.md from the folder up to planning/"))
    if overview:
        path = planning / canonical.split("/")[1] / _OVERVIEW_FILE
        exists = os.path.lexists(path)
        reason = f"{_rel(root, path)} does not exist"
        plans.append(_Plan(RECORD_OVERVIEW, path if exists else None, reason))
    if finished is not None:
        plans.append(_Plan(RECORD_PROGRESS, planning / _PROGRESS_FILE, ""))
    for plan in plans:
        if plan.path is None:
            continue
        logger.debug("%s target: %s", plan.record, plan.path)
        if _is_symlink(plan.path):
            raise PlatformError(
                f"{plan.path} is a symlink; the writers replace only a regular file"
            )
    return plans


def _snapshot(disk: _ValidationPass, path: Path, rel: str) -> _Snapshot:
    """Return the bytes the disk pass validated; a target gone since it was planned has none."""
    snapshot = disk.snapshots.get(path)
    if snapshot is None:
        raise PlatformError(f"{rel} changed during the call; rerun")
    return snapshot


def _replace_in_order(
    root: Path, changed: List[Tuple[Path, str]], disk: _ValidationPass, dry_run: bool
) -> None:
    """Re-read each changed file, compare it with the disk pass's bytes, then replace it unless dry_run."""
    replaced: List[str] = []
    for path, text in changed:
        rel = _rel(root, path)
        current = _reread(path)
        if current is None or current.data != disk.snapshots[path].data:
            raise PlatformError(_with_replaced(f"{rel} changed during the call", replaced))
        if dry_run:
            continue
        try:
            _replace_file(path, text, current.mode)
        except PlatformError as err:
            raise PlatformError(_with_replaced(str(err), replaced)) from err
        logger.debug("replaced %s", rel)
        replaced.append(rel)


class PlanningStatusHandler:
    """Validate the planning tree, report the work in flight and write its progress, status and overview records."""

    def __init__(self, cwd: Optional[Path] = None) -> None:
        """Initialize with `cwd`, the directory git runs in (default Path.cwd())."""
        self._cwd = cwd or Path.cwd()

    def _validate(self, require_main_checkout: bool = False) -> Tuple[Path, Validation]:
        root = get_repo_root(
            self._cwd, context="'projctl planning'", require_main_checkout=require_main_checkout
        )
        return root, _ValidationPass(root).run()

    def verify(self) -> Validation:
        """Validate every record; raise PlanningRecordError listing each malformed one."""
        return self._validate()[1]

    def report(self, scope: str = SCOPE_ACTIVE) -> StatusReport:
        """Validate, then report the Active entries' folders (SCOPE_ACTIVE) or every folder (SCOPE_ALL)."""
        root, validation = self._validate()
        if scope == SCOPE_ALL:
            items = list(validation.items)
        else:
            by_folder = {item.folder: item for item in validation.items}
            items = [by_folder[folder] for folder in validation.active]
        output = _run_git(
            ["--no-optional-locks", "status", "--porcelain=v2", "--branch", "-z"], self._cwd
        )
        branch, changed = parse_porcelain_v2(output)
        return StatusReport(
            repo=root.name,
            scope=scope,
            updated=validation.updated,
            branch=branch,
            changed=changed,
            items=items,
        )

    def record(self, folder: str, key: str, text: str, dry_run: bool = False) -> RecordResult:
        """Add or update `<key>: <text>` in `folder`'s Active entry; PlanningRecordError on a finding.
        PlatformError for a refused input, a duplicated key, a concurrent change or failed I/O."""
        _refuse(_input_problem(folder, key, text))
        root = self._main_root()
        planning = root / PLANNING_DIR
        path = planning / _PROGRESS_FILE
        logger.debug("record root: %s", root)
        if _is_symlink(path):
            raise PlatformError(f"{path} is a symlink; record replaces only a regular file")
        canonical = _resolve_folder(root, folder)
        logger.debug("record folder: %s", canonical)
        progress = self._run_pass(_ValidationPass(root), "disk")
        lines, inserted = _edit(progress, canonical, key, text)
        if lines == progress.lines:
            return RecordResult(OUTCOME_UNCHANGED, canonical, key, dry_run)
        assert progress.updated_line is not None  # the disk pass raised R2 otherwise
        updated_index = progress.updated_line - 1
        if inserted is not None and inserted <= updated_index:
            updated_index += 1
        _set_updated(lines, updated_index + 1, _today())
        candidate = "\n".join(lines)
        self._run_pass(_ValidationPass(root, candidate), "candidate")
        current = _reread(path)
        if progress.data is None or current is None or current.data != progress.data:
            raise PlatformError("progress.md changed during the call; rerun")
        if not dry_run:
            _replace_file(path, candidate, current.mode)
        return RecordResult(OUTCOME_WRITTEN, canonical, key, dry_run)

    def record_status(
        self,
        folder: str,
        phase: Optional[str] = None,
        notes: Optional[str] = None,
        dry_run: bool = False,
    ) -> WriteResult:
        """Write `folder`'s phase, notes or both into its nearest status.md; PlanningRecordError on a finding."""
        if phase is None and notes is None:
            raise PlatformError("give --phase or --notes, or both")
        _refuse(_folder_problem(folder) or _cell_values_problem(phase, notes))
        return self._write(folder, dry_run, status=(phase, notes))[0]

    def record_overview(self, folder: str, text: str, dry_run: bool = False) -> WriteResult:
        """Write `folder`'s line under `## Work items` of its goal's overview.md; PlanningRecordError on a finding."""
        _refuse(_folder_problem(folder) or _value_problem("text", text))
        return self._write(folder, dry_run, overview=text)[0]

    def complete(
        self,
        folder: str,
        text: str,
        *,
        phase: str,
        notes: str,
        overview: str,
        dry_run: bool = False,
    ) -> List[WriteResult]:
        """Write the status and overview records, then move `folder` from Active to the finished list."""
        _refuse(
            _folder_problem(folder)
            or _value_problem("text", text)
            or _cell_values_problem(phase, notes)
            or _value_problem("overview", overview)
        )
        return self._write(folder, dry_run, status=(phase, notes), overview=overview, finished=text)

    def _main_root(self) -> Path:
        return get_repo_root(self._cwd, context="'projctl planning'", require_main_checkout=True)

    def _write(
        self,
        folder: str,
        dry_run: bool,
        *,
        status: Optional[Tuple[Optional[str], Optional[str]]] = None,
        overview: Optional[str] = None,
        finished: Optional[str] = None,
    ) -> List[WriteResult]:
        """Validate, edit each planned record, validate the edits, then replace each changed file in order."""
        root = self._main_root()
        canonical = _resolve_folder(root, folder)
        logger.debug("writer root: %s", root)
        logger.debug("writer folder: %s", canonical)
        plans = _plan_records(root, canonical, status is not None, overview is not None, finished)
        targets = [plan.path for plan in plans if plan.path and plan.record != RECORD_PROGRESS]
        disk = _ValidationPass(root, targets=targets)
        self._run_pass(disk, "disk")
        edits: Dict[str, Tuple[Optional[str], str]] = {}
        for plan in plans:
            if plan.path is None:
                continue
            rel = _rel(root, plan.path)
            old = _snapshot(disk, plan.path, rel).data.decode("utf-8")
            if plan.record == RECORD_STATUS:
                assert status is not None
                if plan.path.parent == root / canonical:
                    edits[plan.record] = _field_edit(old, rel, *status)
                else:
                    edits[plan.record] = _row_edit(old, rel, f"{canonical}/", *status)
            elif plan.record == RECORD_OVERVIEW:
                assert overview is not None
                edits[plan.record] = (_overview_edit(old, canonical, overview), "")
            else:
                assert finished is not None
                edits[plan.record] = (
                    _completion_edit(disk.progress, canonical, finished, _today()),
                    "",
                )
        return self._commit(root, canonical, plans=plans, edits=edits, disk=disk, dry_run=dry_run)

    def _commit(
        self,
        root: Path,
        canonical: str,
        *,
        plans: List[_Plan],
        edits: Dict[str, Tuple[Optional[str], str]],
        disk: _ValidationPass,
        dry_run: bool,
    ) -> List[WriteResult]:
        results: List[WriteResult] = []
        changed: List[Tuple[Path, str]] = []
        for plan in plans:
            new, reason = edits.get(plan.record, (None, plan.absent))
            if plan.path is None or new is None:
                results.append(WriteResult(plan.record, OUTCOME_ABSENT, canonical, reason, dry_run))
                continue
            same = new.encode("utf-8") == _snapshot(disk, plan.path, _rel(root, plan.path)).data
            outcome = OUTCOME_UNCHANGED if same else OUTCOME_WRITTEN
            results.append(
                WriteResult(plan.record, outcome, canonical, _rel(root, plan.path), dry_run)
            )
            if not same:
                changed.append((plan.path, new))
        if changed:
            targets = [plan.path for plan in plans if plan.path and plan.record != RECORD_PROGRESS]
            self._run_pass(
                _ValidationPass(root, candidates=dict(changed), targets=targets), "candidate"
            )
            _replace_in_order(root, changed, disk, dry_run)
        return results

    @staticmethod
    def _run_pass(validation_pass: _ValidationPass, name: str) -> _Progress:
        try:
            validation_pass.run()
        except PlanningRecordError as err:
            logger.debug("%s pass: %d finding(s)", name, len(err.findings))
            raise
        logger.debug("%s pass: valid", name)
        return validation_pass.progress
