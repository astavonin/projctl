"""CLI-to-gh integration tests for `update issue` blockers and description on GitHub.

The stub sits at `run_gh_command`, the process boundary, and models the server's
issue and blocked-by state, so each test asserts what GitHub would hold after the command.
"""

import argparse
import json
import logging
from pathlib import Path
from typing import Dict, List, Optional, Set, Tuple
from unittest.mock import patch

import pytest

from projctl.cli import _has_github_issue_edit, main
from projctl.exceptions import PlatformError
from projctl.utils.guard_rules import denylist_path
from tests.guard_harness import TERM_CLIENT

REPO = "owner/test-repo"
OTHER_REPO = "owner/other-repo"
ISSUE_DB_IDS = {5: 7005, 9: 7009, 12: 7012}
OTHER_REPO_ISSUE_9_ID = 8009
OLD_TITLE = "old title"
OLD_BODY = "old body"


class FakeGitHub:
    """Models `gh issue` edits and the issue endpoints `gh api` reaches."""

    def __init__(
        self, blocked_by: Optional[Dict[int, List[int]]] = None, refuse_edit: bool = False
    ) -> None:
        self.blocked_by: Dict[int, List[int]] = blocked_by or {}
        self.refuse_edit = refuse_edit
        self.titles: Dict[int, str] = {n: OLD_TITLE for n in ISSUE_DB_IDS}
        self.bodies: Dict[int, str] = {n: OLD_BODY for n in ISSUE_DB_IDS}
        self.closed: Set[int] = set()
        self.calls: List[List[str]] = []

    @property
    def writes(self) -> List[Tuple[str, str]]:
        """(method, endpoint) of every non-GET call made."""
        return [
            (m, e)
            for m, e, _ in (self._parse(c) for c in self.calls if c and c[0] == "api")
            if m != "GET"
        ]

    @staticmethod
    def _parse(cmd: List[str]) -> Tuple[str, str, Dict[str, str]]:
        method = cmd[cmd.index("-X") + 1] if "-X" in cmd else "GET"
        endpoint = next(tok for tok in cmd if tok.startswith("repos/"))
        fields = {}
        for flag in ("-F", "-f"):
            for i, tok in enumerate(cmd):
                if tok == flag:
                    key, _, value = cmd[i + 1].partition("=")
                    fields[key] = value
        return method, endpoint, fields

    @staticmethod
    def _issue(db_id: int) -> dict:
        if db_id == OTHER_REPO_ISSUE_9_ID:
            repo, number = OTHER_REPO, 9
        else:
            repo, number = REPO, next(n for n, i in ISSUE_DB_IDS.items() if i == db_id)
        return {
            "id": db_id,
            "number": number,
            "repository_url": f"https://api.github.com/repos/{repo}",
        }

    def _change_issue(self, action: str, number: int, options: List[str]) -> None:
        if action == "close":
            self.closed.add(number)
        elif action == "edit":
            if self.refuse_edit:
                raise PlatformError("gh: Validation Failed (HTTP 422)")
            fields = dict(zip(options[::2], options[1::2]))
            self.titles[number] = fields.get("--title", self.titles[number])
            self.bodies[number] = fields.get("--body", self.bodies[number])

    def __call__(self, cmd: List[str]) -> str:
        self.calls.append(list(cmd))
        if cmd[0] == "issue":
            self._change_issue(cmd[1], int(cmd[2]), cmd[3:])
        if cmd[0] != "api":
            return ""
        method, endpoint, fields = self._parse(cmd)
        path = endpoint.split("?")[0].removeprefix(f"repos/{REPO}/issues/").split("/")
        number = int(path[0])
        if number not in ISSUE_DB_IDS:
            raise PlatformError("gh: Not Found (HTTP 404)")
        if len(path) == 1 and method == "GET":
            return json.dumps(self._issue(ISSUE_DB_IDS[number]))
        current = self.blocked_by.setdefault(number, [])
        if path[1:] == ["dependencies", "blocked_by"] and method == "GET":
            return json.dumps([self._issue(i) for i in current])
        if path[1:] == ["dependencies", "blocked_by"] and method == "POST":
            if int(fields["issue_id"]) == ISSUE_DB_IDS[number]:
                raise PlatformError("gh: Validation Failed (HTTP 422)")
            current.append(int(fields["issue_id"]))
            return json.dumps(self._issue(int(fields["issue_id"])))
        if path[1:3] == ["dependencies", "blocked_by"] and method == "DELETE":
            blocker = int(path[3])
            if blocker not in current:
                raise PlatformError("gh: Not Found (HTTP 404)")
            current.remove(blocker)
            return ""
        raise AssertionError(f"unexpected gh call: {cmd}")

    def blocker_numbers(self, number: int) -> List[int]:
        """Issue numbers currently blocking `number`."""
        return [self._issue(i)["number"] for i in self.blocked_by.get(number, [])]


@pytest.fixture
def github_config(tmp_path: Path) -> Path:
    cfg = tmp_path / "config.yaml"
    cfg.write_text(f"platform: github\ngithub:\n  repo: {REPO}\n")
    return cfg


def _run(cfg: Path, fake: FakeGitHub, *args: str, resource: str = "issue") -> int:
    with patch("projctl.handlers.github_updater.run_gh_command", side_effect=fake):
        return main(["--config", str(cfg), "update", resource, *args])


class TestAddBlockerOnGithub:
    """`--add-blocker` records a blocked-by link through the dependencies API."""

    def test_add_blocker_creates_blocked_by_link(
        self, github_config: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        fake = FakeGitHub()

        with caplog.at_level(logging.INFO):
            rc = _run(github_config, fake, "5", "--add-blocker", "9")

        assert rc == 0
        assert fake.blocker_numbers(5) == [9]
        assert fake.writes == [("POST", f"repos/{REPO}/issues/5/dependencies/blocked_by")]
        assert "Updated issue" not in caplog.text

    def test_add_blocker_accepts_hash_prefixed_references(self, github_config: Path) -> None:
        fake = FakeGitHub()

        rc = _run(github_config, fake, "#5", "--add-blocker", "#9")

        assert rc == 0
        assert fake.blocker_numbers(5) == [9]

    def test_add_existing_blocker_writes_nothing_and_says_so(
        self, github_config: Path, capsys: pytest.CaptureFixture, caplog: pytest.LogCaptureFixture
    ) -> None:
        fake = FakeGitHub(blocked_by={5: [ISSUE_DB_IDS[9]]})

        with caplog.at_level(logging.INFO):
            rc = _run(github_config, fake, "5", "--add-blocker", "9")

        assert rc == 0
        assert fake.writes == []
        out = capsys.readouterr().out
        assert "already blocked by #9" in out
        assert "✓" not in out + caplog.text
        assert "Updated issue" not in caplog.text

    def test_add_blocker_to_missing_issue_exits_nonzero_without_success_line(
        self, github_config: Path, capsys: pytest.CaptureFixture, caplog: pytest.LogCaptureFixture
    ) -> None:
        fake = FakeGitHub()

        with caplog.at_level(logging.INFO):
            rc = _run(github_config, fake, "5", "--add-blocker", "404")

        assert rc == 1
        assert fake.writes == []
        assert "✓" not in capsys.readouterr().out + caplog.text

    def test_add_blocker_dry_run_makes_no_gh_call(
        self, github_config: Path, capsys: pytest.CaptureFixture
    ) -> None:
        fake = FakeGitHub()

        rc = _run(github_config, fake, "5", "--add-blocker", "9", "--dry-run")

        assert rc == 0
        assert fake.calls == []
        assert "issues/5/dependencies/blocked_by" in capsys.readouterr().out

    def test_add_blocker_alongside_title_applies_both(
        self, github_config: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        fake = FakeGitHub()

        with caplog.at_level(logging.INFO):
            rc = _run(github_config, fake, "5", "--title", "New", "--add-blocker", "9")

        assert rc == 0
        assert ["issue", "edit", "5", "--title", "New"] in fake.calls
        assert fake.blocker_numbers(5) == [9]
        assert "Updated issue 5" in caplog.text

    def test_add_blocker_matching_another_repos_link_number_adds_same_repo_issue(
        self, github_config: Path
    ) -> None:
        fake = FakeGitHub(blocked_by={5: [OTHER_REPO_ISSUE_9_ID]})

        rc = _run(github_config, fake, "5", "--add-blocker", "9")

        assert rc == 0
        assert fake.blocked_by[5] == [OTHER_REPO_ISSUE_9_ID, ISSUE_DB_IDS[9]]
        post = next(c for c in fake.calls if "POST" in c)
        assert f"issue_id={ISSUE_DB_IDS[9]}" in post

    def test_add_blocker_refused_by_server_exits_nonzero_without_success_line(
        self, github_config: Path, capsys: pytest.CaptureFixture, caplog: pytest.LogCaptureFixture
    ) -> None:
        fake = FakeGitHub()

        with caplog.at_level(logging.INFO):
            rc = _run(github_config, fake, "5", "--add-blocker", "5")

        assert rc == 1
        assert fake.blocker_numbers(5) == []
        assert "HTTP 422" in caplog.text
        assert "✓" not in capsys.readouterr().out + caplog.text

    def test_add_blocker_url_reference_is_refused_before_any_gh_call(
        self, github_config: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        fake = FakeGitHub()
        url = f"https://github.com/{REPO}/issues/9"

        rc = _run(github_config, fake, "5", "--add-blocker", url)

        assert rc == 1
        assert fake.calls == []
        assert "Cannot parse reference" in caplog.text


class TestRemoveBlockerOnGithub:
    """`--remove-blocker` deletes an existing blocked-by link, and refuses a missing one."""

    def test_remove_blocker_deletes_blocked_by_link(
        self, github_config: Path, capsys: pytest.CaptureFixture
    ) -> None:
        fake = FakeGitHub(blocked_by={5: [ISSUE_DB_IDS[9], ISSUE_DB_IDS[12]]})

        rc = _run(github_config, fake, "5", "--remove-blocker", "9")

        assert rc == 0
        assert fake.blocker_numbers(5) == [12]
        assert fake.writes == [
            ("DELETE", f"repos/{REPO}/issues/5/dependencies/blocked_by/{ISSUE_DB_IDS[9]}")
        ]
        assert "✓ Removed" in capsys.readouterr().out

    def test_remove_absent_blocker_exits_nonzero_without_success_line(
        self, github_config: Path, capsys: pytest.CaptureFixture, caplog: pytest.LogCaptureFixture
    ) -> None:
        fake = FakeGitHub()

        with caplog.at_level(logging.INFO):
            rc = _run(github_config, fake, "5", "--remove-blocker", "9")

        assert rc == 1
        assert fake.writes == []
        assert "No blocked-by link" in caplog.text
        assert "✓" not in capsys.readouterr().out + caplog.text

    def test_remove_blocker_dry_run_reads_but_writes_nothing(
        self, github_config: Path, capsys: pytest.CaptureFixture
    ) -> None:
        fake = FakeGitHub(blocked_by={5: [ISSUE_DB_IDS[9]]})

        rc = _run(github_config, fake, "5", "--remove-blocker", "9", "--dry-run")

        assert rc == 0
        assert fake.writes == []
        assert fake.blocker_numbers(5) == [9]
        assert f"blocked_by/{ISSUE_DB_IDS[9]}" in capsys.readouterr().out

    def test_remove_absent_blocker_under_dry_run_exits_nonzero(
        self, github_config: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        fake = FakeGitHub()

        rc = _run(github_config, fake, "5", "--remove-blocker", "9", "--dry-run")

        assert rc == 1
        assert fake.writes == []
        assert "No blocked-by link" in caplog.text

    def test_remove_blocker_leaves_another_repos_link_with_the_same_number(
        self, github_config: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        fake = FakeGitHub(blocked_by={5: [OTHER_REPO_ISSUE_9_ID]})

        rc = _run(github_config, fake, "5", "--remove-blocker", "9")

        assert rc == 1
        assert fake.writes == []
        assert fake.blocked_by[5] == [OTHER_REPO_ISSUE_9_ID]
        assert "No blocked-by link" in caplog.text

    def test_remove_and_add_blocker_together_swap_the_link(self, github_config: Path) -> None:
        fake = FakeGitHub(blocked_by={5: [ISSUE_DB_IDS[9]]})

        rc = _run(github_config, fake, "5", "--remove-blocker", "9", "--add-blocker", "12")

        assert rc == 0
        assert fake.blocker_numbers(5) == [12]
        assert fake.writes == [
            ("DELETE", f"repos/{REPO}/issues/5/dependencies/blocked_by/{ISSUE_DB_IDS[9]}"),
            ("POST", f"repos/{REPO}/issues/5/dependencies/blocked_by"),
        ]


class TestBlockerLookupFailureWritesNothing:
    """Every blocker lookup runs before any write, so a failed one leaves the issue untouched."""

    @pytest.mark.parametrize(
        "blocker_args",
        [("--remove-blocker", "9"), ("--add-blocker", "404")],
        ids=["absent-link", "missing-blocker-issue"],
    )
    def test_failed_lookup_skips_the_issue_edit(
        self, github_config: Path, blocker_args: Tuple[str, str]
    ) -> None:
        fake = FakeGitHub()

        rc = _run(github_config, fake, "5", "--title", "New", *blocker_args)

        assert rc == 1
        assert not any(c[:2] == ["issue", "edit"] for c in fake.calls)

    def test_failed_add_lookup_keeps_the_link_being_removed(self, github_config: Path) -> None:
        fake = FakeGitHub(blocked_by={5: [ISSUE_DB_IDS[9]]})

        rc = _run(github_config, fake, "5", "--remove-blocker", "9", "--add-blocker", "404")

        assert rc == 1
        assert fake.writes == []
        assert fake.blocker_numbers(5) == [9]


class TestBlockerFlagValidation:
    """Blockers stay issue-only on GitHub, and an empty reference is refused by flag name."""

    @pytest.mark.parametrize("flag", ["--add-blocker", "--remove-blocker"])
    def test_blocker_flag_on_pr_is_rejected_by_name(
        self, github_config: Path, caplog: pytest.LogCaptureFixture, flag: str
    ) -> None:
        fake = FakeGitHub()

        rc = _run(github_config, fake, "7", flag, "9", resource="mr")

        assert rc == 1
        assert fake.calls == []
        assert flag in caplog.text

    @pytest.mark.parametrize("resource", ["issue", "mr"])
    @pytest.mark.parametrize("flag", ["--add-blocker", "--remove-blocker"])
    def test_empty_blocker_reference_is_rejected_by_name(
        self,
        github_config: Path,
        capsys: pytest.CaptureFixture,
        caplog: pytest.LogCaptureFixture,
        resource: str,
        flag: str,
    ) -> None:
        fake = FakeGitHub()

        with caplog.at_level(logging.INFO):
            rc = _run(github_config, fake, "5", flag, "", resource=resource)

        assert rc == 1
        assert fake.calls == []
        assert f"{flag} requires a non-empty" in caplog.text
        assert "✓" not in capsys.readouterr().out + caplog.text


class TestDescriptionOnGithub:
    """`--description` replaces the issue body through `gh issue edit --body`."""

    def test_description_replaces_the_issue_body(self, github_config: Path) -> None:
        fake = FakeGitHub()

        rc = _run(github_config, fake, "5", "--description", "new body")

        assert rc == 0
        assert fake.bodies[5] == "new body"
        assert fake.calls == [["issue", "edit", "5", "--body", "new body"]]

    def test_description_dry_run_previews_the_edit_without_a_gh_call(
        self, github_config: Path, capsys: pytest.CaptureFixture
    ) -> None:
        fake = FakeGitHub()

        rc = _run(github_config, fake, "5", "--description", "new body", "--dry-run")

        assert rc == 0
        assert capsys.readouterr().out == (
            "[DRY RUN] Would execute: gh issue edit 5 --body new body\n"
        )
        assert fake.calls == []

    def test_empty_description_clears_the_body(self, github_config: Path) -> None:
        fake = FakeGitHub()

        rc = _run(github_config, fake, "5", "--description", "")

        assert rc == 0
        assert fake.bodies[5] == ""

    def test_empty_description_dry_run_previews_a_bare_body_flag(
        self, github_config: Path, capsys: pytest.CaptureFixture
    ) -> None:
        fake = FakeGitHub()

        rc = _run(github_config, fake, "5", "--description", "", "--dry-run")

        assert rc == 0
        assert capsys.readouterr().out.rstrip() == (
            "[DRY RUN] Would execute: gh issue edit 5 --body"
        )
        assert fake.calls == []

    def test_title_and_description_travel_in_one_edit(self, github_config: Path) -> None:
        fake = FakeGitHub()

        rc = _run(github_config, fake, "5", "--title", "New", "--description", "new body")

        assert rc == 0
        assert len(fake.calls) == 1
        assert (fake.titles[5], fake.bodies[5]) == ("New", "new body")

    def test_description_with_shell_metacharacters_is_stored_verbatim(
        self, github_config: Path
    ) -> None:
        fake = FakeGitHub()
        body = "- item \"one\"\n\n'two' $(whoami) `id`\n"

        rc = _run(github_config, fake, "5", f"--description={body}")

        assert rc == 0
        assert fake.bodies[5] == body

    def test_refused_edit_exits_nonzero_without_success_line(
        self, github_config: Path, capsys: pytest.CaptureFixture, caplog: pytest.LogCaptureFixture
    ) -> None:
        fake = FakeGitHub(refuse_edit=True)

        with caplog.at_level(logging.INFO):
            rc = _run(github_config, fake, "5", "--description", "new body")

        assert rc == 1
        assert "HTTP 422" in caplog.text
        assert "✓ Updated issue" not in capsys.readouterr().out + caplog.text

    def test_refused_edit_after_close_leaves_the_issue_closed_with_its_old_body(
        self, github_config: Path
    ) -> None:
        fake = FakeGitHub(refuse_edit=True)

        rc = _run(github_config, fake, "5", "--state", "close", "--description", "new body")

        assert rc == 1
        assert [c[:3] for c in fake.calls] == [["issue", "close", "5"], ["issue", "edit", "5"]]
        assert fake.closed == {5}
        assert fake.bodies[5] == OLD_BODY

    def test_empty_description_alongside_blocker_applies_both_and_reports_the_edit(
        self, github_config: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        fake = FakeGitHub()

        with caplog.at_level(logging.INFO):
            rc = _run(github_config, fake, "5", "--description", "", "--add-blocker", "9")

        assert rc == 0
        assert fake.bodies[5] == ""
        assert fake.blocker_numbers(5) == [9]
        assert "✓ Updated issue 5" in caplog.text

    def test_denylisted_description_is_refused_before_any_gh_call(
        self, github_config: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        denylist = denylist_path()
        denylist.parent.mkdir(parents=True)
        denylist.write_text(f"{TERM_CLIENT}\n", encoding="utf-8")
        denylist.chmod(0o600)
        fake = FakeGitHub()

        rc = _run(github_config, fake, "5", "--description", f"for {TERM_CLIENT}")

        assert rc == 1
        assert fake.calls == []
        assert "Nothing was posted" in caplog.text

    @pytest.mark.parametrize(
        "blocker_args",
        [
            (),
            ("--add-blocker", "404"),
            ("--add-blocker", "9"),
            ("--remove-blocker", "404"),
            ("--remove-blocker", "9"),
        ],
        ids=["no-blocker", "add-missing", "add-valid", "remove-missing", "remove-linked"],
    )
    def test_oversized_description_is_refused_before_any_gh_call(
        self, github_config: Path, caplog: pytest.LogCaptureFixture, blocker_args: Tuple[str, ...]
    ) -> None:
        fake = FakeGitHub(blocked_by={5: [ISSUE_DB_IDS[9]]})
        body = "a" * 131072

        rc = _run(
            github_config, fake, "5", "--state", "close", "--description", body, *blocker_args
        )

        assert rc == 1
        assert fake.calls == []
        errors = [r for r in caplog.records if r.levelno == logging.ERROR]
        assert [r.getMessage() for r in errors] == [
            "Error: --description must be shorter than 131072 bytes"
        ]
        assert errors[0].exc_info is None

    def test_pr_title_update_makes_one_title_only_edit(self, github_config: Path) -> None:
        fake = FakeGitHub()

        rc = _run(github_config, fake, "7", "--title", "New", resource="mr")

        assert rc == 0
        assert fake.calls == [["pr", "edit", "7", "--title", "New"]]


@pytest.mark.parametrize("description, expected", [("", True), (None, False)])
def test_issue_edit_is_detected_for_any_given_description(
    description: Optional[str], expected: bool
) -> None:
    args = argparse.Namespace(
        state=None,
        title=None,
        description=description,
        add_label=None,
        remove_label=None,
        assignee=None,
        milestone=None,
    )

    assert _has_github_issue_edit(args) is expected
