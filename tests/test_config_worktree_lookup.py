"""Config search from a linked worktree: real git, real files, `projctl` as a child process."""

import os
import shutil
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Mapping, Optional
from unittest.mock import MagicMock, patch

import pytest

from projctl.cli import main
from tests.conftest import _git_init_committed, _git_worktree_add

pytestmark = pytest.mark.integration

REPO_ROOT = Path(__file__).resolve().parent.parent

GITLAB_CONFIG = "platform: gitlab\ngitlab:\n  default_group: main/group\n"
GITHUB_CONFIG = "platform: github\n"
OPT_OUT_ONLY = "is_public: false\n"


@dataclass(frozen=True)
class Layout:
    """A main checkout and a linked worktree at the place `claude -w` puts one."""

    main: Path
    worktree: Path
    home: Path

    @property
    def user_config(self) -> Path:
        return self.home / ".config" / "projctl" / "config.yaml"

    @property
    def legacy_user_config(self) -> Path:
        return self.home / ".config" / "glab_config.yaml"


def _write(path: Path, text: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def _projctl(
    cwd: Path, *args: str, env: Optional[Mapping[str, str]] = None
) -> "subprocess.CompletedProcess[str]":
    """Run `python -m projctl` from `cwd` with this checkout's package importable."""
    child_env = {k: v for k, v in os.environ.items() if not k.startswith("COV_CORE_")}
    child_env["PYTHONPATH"] = str(REPO_ROOT)
    child_env.update(env or {})
    return subprocess.run(
        [sys.executable, "-m", "projctl", *args],
        cwd=cwd,
        capture_output=True,
        text=True,
        env=child_env,
        check=False,
    )


_SHORT_GIT_DEADLINE_MAIN = (
    "import sys; import projctl.utils.git_helpers as g; g.REV_PARSE_TIMEOUT_SECONDS = 0.5; "
    "from projctl.cli import main; sys.exit(main())"
)


def _projctl_with_short_git_deadline(
    cwd: Path, *args: str, env: Mapping[str, str]
) -> "subprocess.CompletedProcess[str]":
    """Run projctl with a 0.5 s git deadline, under a watchdog that fails a hang."""
    child_env = {k: v for k, v in os.environ.items() if not k.startswith("COV_CORE_")}
    child_env["PYTHONPATH"] = str(REPO_ROOT)
    child_env.update(env)
    return subprocess.run(
        [sys.executable, "-c", _SHORT_GIT_DEADLINE_MAIN, *args],
        cwd=cwd,
        capture_output=True,
        text=True,
        env=child_env,
        check=False,
        timeout=20,
    )


def _warned_lookup_failure_once(stderr: str, cause: str) -> bool:
    lines = [
        line
        for line in stderr.splitlines()
        if "Config search: worktree lookup from" in line and cause in line
    ]
    return len(lines) == 1 and lines[0].startswith("WARNING: ")


def _searched(*paths: Path) -> str:
    return "No config file found. Searched:\n" + "\n".join(f"  - {p}" for p in paths)


def _four_paths(cwd: Path, home: Path) -> str:
    return _searched(
        cwd / "glab_config.yaml",
        cwd / "projctl.yaml",
        home / ".config" / "projctl" / "config.yaml",
        home / ".config" / "glab_config.yaml",
    )


TODAYS_EMPTY_EPILOG = (
    "Config search order (first found wins):\n"
    "  1. --config <path>  (explicit override)\n"
    "  2. ./glab_config.yaml (project-local, legacy)  not found\n"
    "  3. ./projctl.yaml (project-local, preferred)  not found\n"
    "  4. ~/.config/projctl/config.yaml (user config)  not found\n"
    "  5. ~/.config/glab_config.yaml (user config, legacy)  not found\n"
    "  Active: none found (run from a directory with projctl.yaml, or use --config)\n"
)


@pytest.fixture(name="layout")
def layout_fixture(tmp_path: Path) -> Layout:
    main_checkout = tmp_path / "main"
    _git_init_committed(main_checkout)
    worktree = main_checkout / ".claude" / "worktrees" / "wt"
    _git_worktree_add(main_checkout, worktree, "wt-branch")
    return Layout(main_checkout, worktree, Path.home())


def _git(cwd: Path, *args: str) -> None:
    subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True)


def _commit_all(repo: Path) -> None:
    _git(repo, "config", "user.email", "test@example.com")
    _git(repo, "config", "user.name", "Test")
    _write(repo / "README.md", "x\n")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "init")


class TestMainCheckoutConfigFromWorktreeRoot:
    """AC1: a worktree root holding no config loads the main checkout's."""

    def test_config_command_prints_the_main_checkouts_projctl_yaml(self, layout: Layout) -> None:
        main_config = _write(layout.main / "projctl.yaml", GITLAB_CONFIG)

        result = _projctl(layout.worktree, "config")

        assert result.returncode == 0, result.stderr
        assert f"Config file: {main_config}\n" in result.stdout

    @pytest.mark.usefixtures("real_worktree_lookup")
    @pytest.mark.parametrize(
        "argv, dispatched",
        [(["load", "issue", "6"], ("issue", "6")), (["load", "mr", "1"], ("mr", "1"))],
    )
    def test_load_receives_a_config_loaded_from_the_main_checkout(
        self,
        layout: Layout,
        monkeypatch: pytest.MonkeyPatch,
        argv: list,
        dispatched: tuple,
    ) -> None:
        main_config = _write(layout.main / "projctl.yaml", GITLAB_CONFIG)
        monkeypatch.chdir(layout.worktree)

        with (
            patch("projctl.cli.TicketLoader") as loader_cls,
            patch("projctl.cli._dispatch_load") as dispatch,
        ):
            rc = main(argv)

        assert rc == 0
        config = loader_cls.call_args.kwargs["config"]
        assert config.loaded_config_path == main_config
        assert config.get_default_group() == "main/group"
        assert dispatch.call_args.args[1:3] == dispatched

    def test_main_checkout_config_outranks_the_user_wide_config(self, layout: Layout) -> None:
        _write(layout.user_config, GITLAB_CONFIG)
        _write(layout.main / "projctl.yaml", GITHUB_CONFIG)

        result = _projctl(layout.worktree, "config")

        assert result.returncode == 0, result.stderr
        assert "Platform:    github\n" in result.stdout

    def test_a_worktree_outside_the_main_checkout_gains_the_main_checkout_pair(
        self, tmp_path: Path
    ) -> None:
        main_checkout = tmp_path / "main"
        _git_init_committed(main_checkout)
        sibling = tmp_path / "sibling-wt"
        _git_worktree_add(main_checkout, sibling, "sibling")
        main_config = _write(main_checkout / "projctl.yaml", GITLAB_CONFIG)

        result = _projctl(sibling, "config")

        assert result.returncode == 0, result.stderr
        assert f"Config file: {main_config}\n" in result.stdout


class TestWorktreeConfigTakesPrecedence:
    """AC2 and FR-2: a config in the worktree itself still wins."""

    def test_worktree_projctl_yaml_wins_over_the_main_checkouts(self, layout: Layout) -> None:
        _write(layout.main / "projctl.yaml", GITLAB_CONFIG)
        own = _write(layout.worktree / "projctl.yaml", GITHUB_CONFIG)

        result = _projctl(layout.worktree, "config")

        assert f"Config file: {own}\n" in result.stdout

    def test_worktree_glab_config_wins_over_the_main_checkouts_projctl_yaml(
        self, layout: Layout
    ) -> None:
        _write(layout.main / "projctl.yaml", GITLAB_CONFIG)
        own = _write(layout.worktree / "glab_config.yaml", GITHUB_CONFIG)

        result = _projctl(layout.worktree, "config")

        assert f"Config file: {own}\n" in result.stdout

    def test_worktree_file_holding_only_is_public_falls_through_to_the_main_checkout(
        self, layout: Layout
    ) -> None:
        main_config = _write(layout.main / "projctl.yaml", GITLAB_CONFIG)
        _write(layout.worktree / "projctl.yaml", OPT_OUT_ONLY)

        result = _projctl(layout.worktree, "config")

        assert f"Config file: {main_config}\n" in result.stdout

    def test_worktree_subdirectory_never_loads_the_main_checkout_file(self, layout: Layout) -> None:
        _write(layout.main / "projctl.yaml", GITLAB_CONFIG)
        _write(layout.worktree / "projctl.yaml", GITHUB_CONFIG)
        subdir = layout.worktree / "sub"
        subdir.mkdir()

        result = _projctl(subdir, "config")

        assert result.returncode == 1
        assert result.stderr == f"ERROR: {_four_paths(subdir, layout.home)}\n"

    def test_main_checkout_file_holding_only_is_public_falls_through_to_the_user_config(
        self, layout: Layout
    ) -> None:
        _write(layout.main / "projctl.yaml", OPT_OUT_ONLY)
        _write(layout.user_config, GITHUB_CONFIG)

        result = _projctl(layout.worktree, "config")

        assert f"Config file: {layout.user_config}\n" in result.stdout


class TestNoConfigAnywhereFromWorktreeRoot:
    """AC3: the error names every location searched; `merge` reports it as a message."""

    def test_config_command_lists_six_paths_in_search_order(self, layout: Layout) -> None:
        result = _projctl(layout.worktree, "config")

        assert result.returncode == 1
        expected = _searched(
            layout.worktree / "glab_config.yaml",
            layout.worktree / "projctl.yaml",
            layout.main / "glab_config.yaml",
            layout.main / "projctl.yaml",
            layout.user_config,
            layout.legacy_user_config,
        )
        assert result.stderr == f"ERROR: {expected}\n"

    def test_merge_logs_the_no_config_error_without_a_traceback(self, layout: Layout) -> None:
        result = _projctl(layout.worktree, "merge", "1", "--dry-run")

        assert result.returncode == 1
        assert "Traceback" not in result.stderr
        assert result.stderr.startswith("ERROR: No config file found. Searched:\n")
        assert f"  - {layout.main / 'projctl.yaml'}\n" in result.stderr


class TestNoDerivableMainCheckout:
    """FR-4: a reason line where the worktree's main checkout cannot be derived."""

    REASON_PREFIX = "Main checkout not searched: Config search: cannot derive a main checkout"

    def test_worktree_of_a_separate_git_dir_repository_prints_the_reason(
        self, tmp_path: Path
    ) -> None:
        main_checkout = tmp_path / "sepmain"
        git_dir = tmp_path / "sep.git"
        _git(tmp_path, "init", "-q", f"--separate-git-dir={git_dir}", str(main_checkout))
        _commit_all(main_checkout)
        worktree = main_checkout / ".claude" / "worktrees" / "wt"
        _git_worktree_add(main_checkout, worktree, "wt")

        result = _projctl(worktree, "config")

        assert result.returncode == 1
        assert result.stderr == (
            f"ERROR: {_four_paths(worktree, Path.home())}\n"
            f"{self.REASON_PREFIX} from git-common-dir '{git_dir}'.\n"
        )

    def test_worktree_of_a_bare_repository_prints_the_reason(self, tmp_path: Path) -> None:
        source = tmp_path / "source"
        _git_init_committed(source)
        bare = tmp_path / "bare.git"
        _git(tmp_path, "clone", "-q", "--bare", str(source), str(bare))
        worktree = tmp_path / "bare-wt"
        _git_worktree_add(bare, worktree, "wt")

        result = _projctl(worktree, "config")

        assert result.returncode == 1
        assert result.stderr == (
            f"ERROR: {_four_paths(worktree, Path.home())}\n"
            f"{self.REASON_PREFIX} from git-common-dir '{bare}'.\n"
        )

    def test_separate_git_dir_main_checkout_prints_four_paths_and_no_reason(
        self, tmp_path: Path
    ) -> None:
        main_checkout = tmp_path / "sepmain"
        _git(tmp_path, "init", "-q", f"--separate-git-dir={tmp_path / 'sep.git'}", "sepmain")
        _commit_all(main_checkout)

        result = _projctl(main_checkout, "config")

        assert result.returncode == 1
        assert result.stderr == f"ERROR: {_four_paths(main_checkout, Path.home())}\n"

    def test_submodule_checkout_prints_four_paths_and_no_reason(self, tmp_path: Path) -> None:
        source = tmp_path / "source"
        _git_init_committed(source)
        super_repo = tmp_path / "super"
        _git_init_committed(super_repo)
        _git(
            super_repo,
            "-c",
            "protocol.file.allow=always",
            "submodule",
            "add",
            "-q",
            str(source),
            "sub",
        )
        submodule = super_repo / "sub"

        result = _projctl(submodule, "config")

        assert result.returncode == 1
        assert result.stderr == f"ERROR: {_four_paths(submodule, Path.home())}\n"


class TestLookupFailureFallsBackToTodaysSearch:
    """NFR-1: a failed lookup leaves the four candidates and never fails the command."""

    @pytest.fixture(name="orphaned_worktree")
    def orphaned_worktree_fixture(self, tmp_path: Path) -> Path:
        main_checkout = tmp_path / "main"
        _git_init_committed(main_checkout)
        worktree = tmp_path / "orphan-wt"
        _git_worktree_add(main_checkout, worktree, "orphan")
        shutil.move(str(main_checkout), str(tmp_path / "moved"))
        return worktree

    def test_help_from_a_worktree_whose_main_checkout_moved_lists_four_rows(
        self, orphaned_worktree: Path
    ) -> None:
        result = _projctl(orphaned_worktree, "--help")

        assert result.returncode == 0, result.stderr
        assert TODAYS_EMPTY_EPILOG in result.stdout
        assert _warned_lookup_failure_once(result.stderr, "Not in a git repository")

    def test_config_from_a_worktree_whose_main_checkout_moved_prints_four_paths(
        self, orphaned_worktree: Path
    ) -> None:
        result = _projctl(orphaned_worktree, "config")

        assert result.returncode == 1
        assert result.stderr.endswith(f"ERROR: {_four_paths(orphaned_worktree, Path.home())}\n")
        assert _warned_lookup_failure_once(result.stderr, "Not in a git repository")

    def test_help_and_config_with_git_absent_from_path_fall_back(
        self, layout: Layout, tmp_path: Path
    ) -> None:
        empty_bin = tmp_path / "empty-bin"
        empty_bin.mkdir()
        env = {"PATH": str(empty_bin)}

        help_result = _projctl(layout.worktree, "--help", env=env)
        config_result = _projctl(layout.worktree, "config", env=env)

        assert help_result.returncode == 0, help_result.stderr
        assert TODAYS_EMPTY_EPILOG in help_result.stdout
        assert config_result.returncode == 1
        assert config_result.stderr.endswith(
            f"ERROR: {_four_paths(layout.worktree, layout.home)}\n"
        )
        assert _warned_lookup_failure_once(help_result.stderr, "git executable not found")
        assert _warned_lookup_failure_once(config_result.stderr, "git executable not found")

    def test_help_and_config_with_a_stalled_git_fall_back_within_the_deadline(
        self, layout: Layout, tmp_path: Path
    ) -> None:
        stalled_bin = tmp_path / "stalled-bin"
        fake_git = _write(stalled_bin / "git", "#!/bin/sh\nexec sleep 30\n")
        fake_git.chmod(0o755)
        env = {"PATH": f"{stalled_bin}{os.pathsep}{os.environ['PATH']}"}

        help_result = _projctl_with_short_git_deadline(layout.worktree, "--help", env=env)
        config_result = _projctl_with_short_git_deadline(layout.worktree, "config", env=env)

        assert help_result.returncode == 0, help_result.stderr
        assert TODAYS_EMPTY_EPILOG in help_result.stdout
        assert config_result.returncode == 1
        assert config_result.stderr.endswith(
            f"ERROR: {_four_paths(layout.worktree, layout.home)}\n"
        )
        assert _warned_lookup_failure_once(help_result.stderr, "did not answer within 0.5s")
        assert _warned_lookup_failure_once(config_result.stderr, "did not answer within 0.5s")

    @pytest.mark.usefixtures("real_worktree_lookup")
    def test_timelog_outside_any_repository_with_no_config_reaches_its_handler(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        plain = tmp_path / "plain"
        plain.mkdir()
        monkeypatch.chdir(plain)

        with patch("projctl.cli.TimelogHandler") as handler_cls:
            rc = main(["timelog", "2026-08-05"])

        assert rc == 0
        handler_cls.return_value.report.assert_called_once_with("2026-08-05", None)


class TestMainCheckoutKeepsTodaysSearch:
    """C-1: the main checkout and its subdirectories see today's four candidates."""

    @pytest.fixture(name="main_dirs")
    def main_dirs_fixture(self, layout: Layout) -> list:
        subdir = layout.main / "tests"
        subdir.mkdir()
        return [layout.main, subdir]

    def test_epilog_and_error_text_equal_todays(self, layout: Layout, main_dirs: list) -> None:
        for cwd in main_dirs:
            help_result = _projctl(cwd, "--help")
            config_result = _projctl(cwd, "config")

            assert TODAYS_EMPTY_EPILOG in help_result.stdout
            assert config_result.stderr == f"ERROR: {_four_paths(cwd, layout.home)}\n"

    @pytest.mark.usefixtures("real_worktree_lookup")
    def test_the_lookup_is_never_called(
        self, main_dirs: list, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        for cwd in main_dirs:
            monkeypatch.chdir(cwd)
            with patch("projctl.config.probe_linked_worktree") as spy:
                rc = main(["config"])

            assert rc == 1
            spy.assert_not_called()


class TestTimelogPlatformGateFromWorktree:
    """`timelog` meets its platform gate through the main checkout's config."""

    def test_github_main_checkout_config_rejects_timelog_before_any_glab_call(
        self, layout: Layout, tmp_path: Path
    ) -> None:
        _write(layout.main / "projctl.yaml", GITHUB_CONFIG)
        fake_bin = tmp_path / "fake-bin"
        marker = tmp_path / "glab-called"
        _write(fake_bin / "glab", f"#!/bin/sh\ntouch '{marker}'\nexit 1\n").chmod(0o755)
        env = {"PATH": f"{fake_bin}{os.pathsep}{os.environ.get('PATH', '')}"}

        result = _projctl(layout.worktree, "timelog", env=env)

        assert result.returncode == 1
        assert "'timelog' command is only supported for GitLab" in result.stderr
        assert not marker.exists()


class TestAutouseLookupStub:
    """The suite-wide stub keeps the lookup's git call off tests that patch `subprocess.run`."""

    def test_main_from_a_real_worktree_root_consumes_no_canned_subprocess_response(
        self, layout: Layout, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _write(layout.worktree / "projctl.yaml", GITLAB_CONFIG)
        monkeypatch.chdir(layout.worktree)
        canned = MagicMock(return_value=subprocess.CompletedProcess([], 0, "", ""))

        with patch("subprocess.run", canned):
            rc = main(["config"])

        assert rc == 0
        canned.assert_not_called()
