import io
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from pre_push import (
    LEAKS_EXIT_CODE,
    RefUpdate,
    check_update,
    command_environment,
    find_on_path,
    find_pre_commit,
    git,
    lint_dockerfiles,
    main,
    new_commits,
    parse_updates,
    run_pre_commit,
    scan_secrets,
)

ZERO = "0" * 40


def run_git(repository: Path, *arguments: str) -> str:
    completed = subprocess.run(
        ["git", "-c", "user.name=Test", "-c", "user.email=test@example.invalid", *arguments],
        cwd=repository,
        env=command_environment(),  # without the GIT_DIR... of git, when the tests run in the pre-push hook
        capture_output=True,
        text=True,
        check=True,
    )
    return completed.stdout.strip()


def write_tool(path: Path, exit_code: int = 0) -> Path:
    """Write a fake tool that appends its arguments to <path>.log; --version succeeds, a check exits with exit_code."""
    path.parent.mkdir(parents=True, exist_ok=True)
    script = f'#!/bin/sh\necho "$@" >> "{path}.log"\n[ "$1" = --version ] && exit 0\nexit {exit_code}\n'
    path.write_text(script, encoding="utf-8")
    path.chmod(0o755)
    return path


def calls(tool: Path) -> list[str]:
    log = Path(f"{tool}.log")
    return log.read_text(encoding="utf-8").splitlines() if log.exists() else []


class RepositoryTestCase(unittest.TestCase):
    """A clone with a bare remote named origin, and one commit pushed to its main branch."""

    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory(prefix="pre-push-test-")
        self.addCleanup(self.temp.cleanup)
        root = Path(self.temp.name)
        self.remote = root / "remote.git"
        self.clone = root / "clone"
        self.bin = root / "bin"
        self.home = root / "home"
        self.bin.mkdir()
        self.home.mkdir()
        run_git(root, "init", "-q", "--bare", "-b", "main", str(self.remote))
        run_git(root, "clone", "-q", str(self.remote), str(self.clone))
        self.root_commit = self.commit("a.py")
        run_git(self.clone, "push", "-q", "origin", "HEAD:main")

    def commit(self, name: str) -> str:
        (self.clone / name).write_text(f"{name}\n", encoding="utf-8")
        run_git(self.clone, "add", name)
        run_git(self.clone, "commit", "-q", "-m", name)
        return run_git(self.clone, "rev-parse", "HEAD")

    def update(self, local_sha: str, remote_sha: str = ZERO) -> RefUpdate:
        return RefUpdate("refs/heads/main", local_sha, "refs/heads/main", remote_sha)


class ParseUpdatesTests(unittest.TestCase):
    def test_reads_the_four_fields_and_ignores_other_lines(self) -> None:
        updates = parse_updates(["refs/heads/a 111 refs/heads/a 000\n", "\n", "broken line\n"])
        self.assertEqual(updates, [RefUpdate("refs/heads/a", "111", "refs/heads/a", "000")])

    def test_a_zero_local_sha_is_a_deletion(self) -> None:
        self.assertTrue(RefUpdate("(delete)", ZERO, "refs/heads/a", "abc").is_deletion)
        self.assertFalse(RefUpdate("refs/heads/a", "abc", "refs/heads/a", ZERO).is_deletion)


class CommandEnvironmentTests(RepositoryTestCase):
    def test_removes_the_git_variables_of_the_hook_and_keeps_the_others(self) -> None:
        environ = {
            "GIT_DIR": "/elsewhere/.git",
            "GIT_INDEX_FILE": "/elsewhere/.git/index",
            "GIT_ASKPASS": "askpass",
            "GIT_CONFIG_KEY_0": "core.x",
            "PATH": "/bin",
        }
        self.assertEqual(
            command_environment(environ),
            {"GIT_ASKPASS": "askpass", "GIT_CONFIG_KEY_0": "core.x", "PATH": "/bin"},
        )

    def test_git_works_on_the_given_repository_even_with_the_git_dir_of_a_hook(self) -> None:
        other = Path(self.temp.name) / "other"
        run_git(Path(self.temp.name), "init", "-q", str(other))
        with mock.patch.dict(os.environ, {"GIT_DIR": str(other / ".git")}):
            self.assertEqual(git(self.clone, "rev-parse", "HEAD"), self.root_commit)


class NewCommitsTests(RepositoryTestCase):
    def test_returns_the_commits_that_the_remote_does_not_have_oldest_first(self) -> None:
        first = self.commit("b.py")
        second = self.commit("c.py")
        self.assertEqual(new_commits(self.clone, self.update(second), "origin"), [first, second])

    def test_returns_nothing_when_the_remote_has_every_commit(self) -> None:
        self.assertEqual(new_commits(self.clone, self.update(self.root_commit), "origin"), [])

    def test_a_push_to_an_unknown_remote_checks_the_whole_history(self) -> None:
        head = self.commit("b.py")
        self.assertEqual(
            new_commits(self.clone, self.update(head), "https://example.invalid/x.git"),
            [
                self.root_commit,
                head,
            ],
        )


class FindToolsTests(RepositoryTestCase):
    def test_prefers_the_venv_of_the_worktree(self) -> None:
        own = write_tool(self.clone / ".venv/bin/pre-commit")
        write_tool(self.home / ".cache/agent-venvs/claude-agent/bin/pre-commit")
        self.assertEqual(find_pre_commit(self.clone, self.home, str(self.bin)), own)

    def test_takes_the_venv_of_the_main_clone_from_a_linked_worktree(self) -> None:
        linked = Path(self.temp.name) / "linked"
        run_git(self.clone, "worktree", "add", "-q", "--detach", str(linked))
        main_venv = write_tool(self.clone / ".venv/bin/pre-commit")
        self.assertEqual(find_pre_commit(linked, self.home, str(self.bin)), main_venv)

    def test_skips_a_venv_that_does_not_run_on_this_side(self) -> None:
        broken = self.clone / ".venv/bin/pre-commit"
        broken.parent.mkdir(parents=True)
        broken.write_text("#!/nonexistent/host/python\n", encoding="utf-8")
        broken.chmod(0o755)
        agent = write_tool(self.home / ".cache/agent-venvs/claude-agent/bin/pre-commit")
        self.assertEqual(find_pre_commit(self.clone, self.home, str(self.bin)), agent)

    def test_falls_back_to_the_path_then_to_nothing(self) -> None:
        self.assertIsNone(find_pre_commit(self.clone, self.home, str(self.bin)))
        on_path = write_tool(self.bin / "pre-commit")
        self.assertEqual(find_pre_commit(self.clone, self.home, str(self.bin)), on_path)

    def test_finds_a_tool_on_the_path_when_it_runs(self) -> None:
        self.assertIsNone(find_on_path("betterleaks", str(self.bin)))
        broken = self.bin / "betterleaks"
        broken.write_text("#!/nonexistent/interpreter\n", encoding="utf-8")
        broken.chmod(0o755)
        self.assertIsNone(find_on_path("betterleaks", str(self.bin)))
        tool = write_tool(self.bin / "betterleaks")
        self.assertEqual(find_on_path("betterleaks", str(self.bin)), tool)


class RunPreCommitTests(RepositoryTestCase):
    def test_checks_the_files_changed_since_the_parent_of_the_oldest_new_commit(self) -> None:
        tool = write_tool(self.bin / "pre-commit")
        first = self.commit("b.py")
        second = self.commit("c.py")
        self.assertTrue(run_pre_commit(tool, self.clone, [first, second]))
        self.assertEqual(
            calls(tool),
            [f"run --hook-stage pre-push --show-diff-on-failure --from-ref {self.root_commit} --to-ref {second}"],
        )

    def test_checks_every_file_when_the_oldest_new_commit_is_a_root_commit(self) -> None:
        tool = write_tool(self.bin / "pre-commit", exit_code=1)
        self.assertFalse(run_pre_commit(tool, self.clone, [self.root_commit]))
        self.assertEqual(calls(tool), ["run --hook-stage pre-push --show-diff-on-failure --all-files"])


class LintDockerfilesTests(RepositoryTestCase):
    def test_lints_every_dockerfile_of_the_repository_with_the_configuration(self) -> None:
        self.commit("Dockerfile")
        (self.clone / "services").mkdir()
        self.commit("services/Dockerfile")
        self.commit("Dockerfile.md")
        tool = write_tool(self.bin / "hadolint")
        output = io.StringIO()
        self.assertTrue(lint_dockerfiles(tool, self.clone, output))
        self.assertEqual(calls(tool), ["--no-color --config .hadolint.yaml Dockerfile services/Dockerfile"])
        self.assertEqual(output.getvalue(), "")

    def test_a_finding_refuses_the_push(self) -> None:
        self.commit("Dockerfile")
        tool = write_tool(self.bin / "hadolint", exit_code=1)
        output = io.StringIO()
        self.assertFalse(lint_dockerfiles(tool, self.clone, output))
        self.assertIn("hadolint found a problem", output.getvalue())

    def test_a_repository_without_dockerfile_has_nothing_to_lint(self) -> None:
        tool = write_tool(self.bin / "hadolint", exit_code=1)
        self.assertTrue(lint_dockerfiles(tool, self.clone, io.StringIO()))
        self.assertEqual(calls(tool), [])


class ScanSecretsTests(RepositoryTestCase):
    def scan(self, exit_code: int) -> tuple[bool, str, Path]:
        tool = write_tool(self.bin / "betterleaks", exit_code=exit_code)
        output = io.StringIO()
        passed = scan_secrets(tool, self.clone, self.update(self.root_commit), "origin", output)
        return passed, output.getvalue(), tool

    def test_scans_the_pushed_commits_with_the_findings_redacted(self) -> None:
        passed, text, tool = self.scan(0)
        self.assertTrue(passed)
        self.assertEqual(text, "")
        self.assertEqual(
            calls(tool),
            [
                (
                    f"git --no-banner --redact --verbose --exit-code={LEAKS_EXIT_CODE} "
                    f"--log-opts={self.root_commit} --not --remotes=origin {self.clone}"
                )
            ],
        )

    def test_a_finding_refuses_the_push(self) -> None:
        passed, text, _ = self.scan(LEAKS_EXIT_CODE)
        self.assertFalse(passed)
        self.assertIn("found a secret", text)

    def test_an_error_of_the_tool_refuses_the_push(self) -> None:
        passed, text, _ = self.scan(1)
        self.assertFalse(passed)
        self.assertIn("failed (exit code 1)", text)


class CheckUpdateTests(RepositoryTestCase):
    def test_warns_when_the_pushed_commit_is_not_checked_out(self) -> None:
        pushed = self.commit("b.py")
        self.commit("c.py")
        tool = write_tool(self.bin / "pre-commit")
        output = io.StringIO()
        tools = {"pre-commit": tool, "hadolint": None, "betterleaks": None}
        self.assertTrue(check_update(self.update(pushed), "origin", self.clone, tools, output))
        self.assertIn("isn't the checked-out commit", output.getvalue())


class MainTests(RepositoryTestCase):
    def setUp(self) -> None:
        super().setUp()
        cwd = Path.cwd()
        os.chdir(self.clone)
        self.addCleanup(os.chdir, cwd)
        self.environ = {"PATH": str(self.bin), "HOME": str(self.home)}

    def run_main(self, lines: list[str]) -> tuple[int, str]:
        output = io.StringIO()
        code = main(["origin", str(self.remote)], lines, self.environ, output)
        return code, output.getvalue()

    def push_line(self, sha: str) -> str:
        return f"refs/heads/main {sha} refs/heads/main {self.root_commit}\n"

    def test_a_deletion_has_nothing_to_check(self) -> None:
        code, text = self.run_main([f"(delete) {ZERO} refs/heads/old {self.root_commit}\n"])
        self.assertEqual((code, text), (0, ""))

    def test_missing_tools_are_warned_and_skipped_without_refusing_the_push(self) -> None:
        code, text = self.run_main([self.push_line(self.commit("b.py"))])
        self.assertEqual(code, 0)
        self.assertIn("WARNING pre-push: pre-commit not found", text)
        self.assertIn("WARNING pre-push: betterleaks not found", text)
        self.assertIn("WARNING pre-push: hadolint not found", text)
        self.assertIn("SKIPPED: betterleaks, hadolint, pre-commit", text)

    def test_missing_tools_refuse_the_push_in_the_container_of_the_agent(self) -> None:
        write_tool(self.bin / "betterleaks")
        write_tool(self.bin / "hadolint")
        self.environ["AGENT_SLOT"] = "1"
        code, text = self.run_main([self.push_line(self.commit("b.py"))])
        self.assertEqual(code, 1)
        self.assertIn("pre-commit not found: the push is REFUSED (container of the agent", text)
        self.assertNotIn("betterleaks not found", text)
        self.assertNotIn("hadolint not found", text)
        self.assertIn("missing in the container of the agent: pre-commit: the push is refused", text)

    def test_every_check_passes_in_the_container_of_the_agent(self) -> None:
        write_tool(self.bin / "pre-commit")
        write_tool(self.bin / "hadolint")
        write_tool(self.bin / "betterleaks")
        self.environ["AGENT_SLOT"] = "1"
        code, text = self.run_main([self.push_line(self.commit("b.py"))])
        self.assertEqual(code, 0)
        self.assertIn("all checks passed", text)

    def test_every_check_passes(self) -> None:
        write_tool(self.bin / "pre-commit")
        hadolint = write_tool(self.bin / "hadolint")
        write_tool(self.bin / "betterleaks")
        code, text = self.run_main([self.push_line(self.commit("Dockerfile"))])
        self.assertEqual(code, 0)
        self.assertIn("1 new commit(s) to check", text)
        self.assertIn("all checks passed", text)
        self.assertEqual(calls(hadolint), ["--version", "--no-color --config .hadolint.yaml Dockerfile"])

    def test_a_failing_check_refuses_the_push_after_running_the_other_checks(self) -> None:
        write_tool(self.bin / "pre-commit", exit_code=1)
        hadolint = write_tool(self.bin / "hadolint")
        betterleaks = write_tool(self.bin / "betterleaks")
        code, text = self.run_main([self.push_line(self.commit("Dockerfile"))])
        self.assertEqual(code, 1)
        self.assertIn("the push is refused", text)
        self.assertEqual(len(calls(hadolint)), 2)  # --version, then the lint
        self.assertEqual(len(calls(betterleaks)), 2)  # --version, then the scan

    def test_a_dockerfile_finding_refuses_the_push(self) -> None:
        write_tool(self.bin / "pre-commit")
        write_tool(self.bin / "hadolint", exit_code=1)
        write_tool(self.bin / "betterleaks")
        code, text = self.run_main([self.push_line(self.commit("Dockerfile"))])
        self.assertEqual(code, 1)
        self.assertIn("hadolint found a problem", text)

    def test_a_ref_without_new_commit_is_not_checked(self) -> None:
        pre_commit = write_tool(self.bin / "pre-commit")
        write_tool(self.bin / "betterleaks")
        code, text = self.run_main([self.push_line(self.root_commit)])
        self.assertEqual(code, 0)
        self.assertIn("no new commit to check", text)
        self.assertEqual(calls(pre_commit), ["--version"])


if __name__ == "__main__":
    unittest.main()
