#!/usr/bin/env python3
"""Git pre-push hook of the repository (see README, "Development"), run by githooks/pre-push.

For each pushed ref, the commits that the remote doesn't have yet are checked:
- pre-commit: the hooks of .pre-commit-config.yaml, on the files changed by these commits
- hadolint: the lint of the Dockerfiles of the repository, with the configuration .hadolint.yaml
- Betterleaks: a scan for secrets of these commits, with the findings redacted

A failing check refuses the push. A tool that can't be found or run is reported with a visible warning that says how
to install it: on the host, its check is skipped and the push goes on; in the container of the agent (AGENT_SLOT set by
launch.sh), where the tools are always expected, the push is refused (strict mode).

The same script runs from the host and from the container of the agent: pre-commit is taken from the first virtual
environment that runs on the current side (see find_pre_commit).
Uses the standard library only.
"""

import os
import shutil
import subprocess  # nosec B404  # git and the tools of the checks, with a list of arguments
import sys
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Final, TextIO

PREFIX: Final = "pre-push:"
BANNER_WIDTH: Final = 100
AGENT_VENV: Final = Path(".cache/agent-venvs/claude-agent")
VERSION_TIMEOUT_SECONDS: Final = 30
# Set by launch.sh in the container of the agent only: the missing tools then refuse the push.
STRICT_MODE_VARIABLE: Final = "AGENT_SLOT"
# Exit code asked from Betterleaks for a finding, so that a finding and an error of the tool are told apart.
LEAKS_EXIT_CODE: Final = 2

PRE_COMMIT_HINT: Final = (
    "Create the development environment of the clone (README, 'Development'):",
    "  host:      python3 -m venv --upgrade-deps .venv && .venv/bin/pip install -r requirements-dev.txt",
    "  container: python3 -m venv --upgrade-deps ~/.cache/agent-venvs/claude-agent",
    "             ~/.cache/agent-venvs/claude-agent/bin/pip install -r requirements-dev.txt",
)
BETTERLEAKS_HINT: Final = (
    "Betterleaks is part of the agent image. On the host, install the version of the Dockerfile",
    "(stage betterleaks-source) from https://github.com/betterleaks/betterleaks/releases into the PATH.",
)
HADOLINT_HINT: Final = (
    "hadolint is part of the agent image. On the host, install the version of the Dockerfile",
    "(stage hadolint-source) from https://github.com/hadolint/hadolint/releases into the PATH.",
)
HADOLINT_CONFIG: Final = ".hadolint.yaml"
# Dockerfiles of the repository, at the root and in any folder.
DOCKERFILES: Final = ":(glob)**/Dockerfile"


# Variables of git kept for the commands of the hook: the other GIT_* variables, which git sets while it runs a hook
# (e.g. GIT_DIR), would make the git commands of the checks, such as those of the tests in temporary repositories,
# work on this repository instead. Same list as pre-commit (pre_commit.git.no_git_env).
KEPT_GIT_VARIABLES: Final = frozenset(
    {
        "GIT_EXEC_PATH",
        "GIT_SSH",
        "GIT_SSH_COMMAND",
        "GIT_SSL_CAINFO",
        "GIT_SSL_NO_VERIFY",
        "GIT_CONFIG_COUNT",
        "GIT_HTTP_PROXY_AUTHMETHOD",
        "GIT_ALLOW_PROTOCOL",
        "GIT_ASKPASS",
    }
)


def command_environment(environ: Mapping[str, str] | None = None) -> dict[str, str]:
    """Return the environment of the commands run by the hook, without the GIT_* variables set by git for the hook."""
    environ = os.environ if environ is None else environ
    return {
        name: value
        for name, value in environ.items()
        if not name.startswith("GIT_")
        or name.startswith(("GIT_CONFIG_KEY_", "GIT_CONFIG_VALUE_"))
        or name in KEPT_GIT_VARIABLES
    }


@dataclass(frozen=True)
class RefUpdate:
    """One line of the standard input of a pre-push hook."""

    local_ref: str
    local_sha: str
    remote_ref: str
    remote_sha: str

    @property
    def is_deletion(self) -> bool:
        """Return whether the push deletes the remote ref (no commit to check)."""
        return set(self.local_sha) == {"0"}


def parse_updates(lines: Iterable[str]) -> list[RefUpdate]:
    """Read the refs that git pushes, one `<local ref> <local sha> <remote ref> <remote sha>` per line."""
    updates: list[RefUpdate] = []
    for line in lines:
        fields = line.split()
        if len(fields) == 4:  # noqa: PLR2004  # the four fields of the pre-push protocol
            updates.append(RefUpdate(*fields))
    return updates


def git(repository: Path, *arguments: str) -> str:
    """Run git in the repository and return its standard output, stripped."""
    # git of the PATH, like git itself when it runs the hook, with a list of arguments, no shell.
    completed = subprocess.run(  # noqa: S603  # nosec B603 B607
        ["git", *arguments],  # noqa: S607
        cwd=repository,
        env=command_environment(),
        capture_output=True,
        text=True,
        check=True,
    )
    return completed.stdout.strip()


def new_commits(repository: Path, update: RefUpdate, remote: str) -> list[str]:
    """Return the pushed commits that no ref of the remote holds yet, oldest first.

    The remote refs known locally are used rather than the remote sha of the update, so that a forced push or a ref
    that wasn't fetched is covered too. A push to a URL (no remote name) checks the whole history of the ref.
    """
    output = git(repository, "rev-list", "--topo-order", "--reverse", update.local_sha, "--not", f"--remotes={remote}")
    return output.split()


def runs(tool: Path) -> bool:
    """Return whether the tool starts on this side (a host virtual environment doesn't start in the container)."""
    try:
        subprocess.run(  # noqa: S603  # nosec B603  # a candidate path of find_pre_commit, no shell
            [str(tool), "--version"],
            env=command_environment(),
            capture_output=True,
            check=True,
            timeout=VERSION_TIMEOUT_SECONDS,
        )
    except (OSError, subprocess.SubprocessError):
        return False
    return True


def find_pre_commit(repository: Path, home: Path, search_path: str | None) -> Path | None:
    """Return the first pre-commit that runs: the .venv of the worktree, of the main clone, the agent venv, the PATH."""
    main_clone = Path(git(repository, "rev-parse", "--path-format=absolute", "--git-common-dir")).parent
    candidates = [
        repository / ".venv/bin/pre-commit",
        main_clone / ".venv/bin/pre-commit",
        home / AGENT_VENV / "bin/pre-commit",
    ]
    on_path = shutil.which("pre-commit", path=search_path)
    if on_path is not None:
        candidates.append(Path(on_path))
    return next((candidate for candidate in candidates if candidate.is_file() and runs(candidate)), None)


def find_on_path(name: str, search_path: str | None) -> Path | None:
    """Return the tool of this name from the PATH, when it runs."""
    on_path = shutil.which(name, path=search_path)
    if on_path is None or not runs(Path(on_path)):
        return None
    return Path(on_path)


def run_pre_commit(tool: Path, repository: Path, commits: Sequence[str]) -> bool:
    """Run the pre-commit hooks on the files changed by the commits; return whether they passed."""
    oldest, newest = commits[0], commits[-1]
    parents = git(repository, "rev-list", "--parents", "-n", "1", oldest).split()[1:]
    scope = ["--from-ref", parents[0], "--to-ref", newest] if parents else ["--all-files"]
    completed = subprocess.run(  # noqa: S603  # nosec B603  # pre-commit found by find_pre_commit, no shell
        [str(tool), "run", "--hook-stage", "pre-push", "--show-diff-on-failure", *scope],
        cwd=repository,
        env=command_environment(),
        check=False,
    )
    return completed.returncode == 0


def lint_dockerfiles(tool: Path, repository: Path, output: TextIO) -> bool:
    """Lint the Dockerfiles of the working tree with hadolint; return whether they passed."""
    dockerfiles = git(repository, "ls-files", "--", DOCKERFILES).splitlines()
    if not dockerfiles:
        return True
    completed = subprocess.run(  # noqa: S603  # nosec B603  # hadolint of the PATH, no shell
        [str(tool), "--no-color", "--config", HADOLINT_CONFIG, *dockerfiles],
        cwd=repository,
        env=command_environment(),
        check=False,
    )
    if completed.returncode != 0:
        print(f"{PREFIX} hadolint found a problem in the Dockerfiles (see above).", file=output)
        return False
    return True


def scan_secrets(tool: Path, repository: Path, update: RefUpdate, remote: str, output: TextIO) -> bool:
    """Scan the pushed commits for secrets, findings redacted; return whether nothing was found."""
    completed = subprocess.run(  # noqa: S603  # nosec B603  # betterleaks of the PATH, no shell
        [
            str(tool),
            "git",
            "--no-banner",
            "--redact",
            "--verbose",
            f"--exit-code={LEAKS_EXIT_CODE}",
            f"--log-opts={update.local_sha} --not --remotes={remote}",
            str(repository),
        ],
        cwd=repository,
        env=command_environment(),
        check=False,
    )
    if completed.returncode == LEAKS_EXIT_CODE:
        print(f"{PREFIX} Betterleaks found a secret in the pushed commits (see above).", file=output)
        return False
    if completed.returncode != 0:
        print(
            f"{PREFIX} Betterleaks failed (exit code {completed.returncode}). In a partial clone (blob:none), an error"
            " 'unable to read <sha>' means that the content of a file isn't local yet: 'git show <sha>' downloads"
            " it, then push again.",
            file=output,
        )
        return False
    return True


def warn(output: TextIO, title: str, lines: Sequence[str]) -> None:
    """Print a framed warning, visible among the output of git push."""
    border = "!" * BANNER_WIDTH
    print(f"\n{border}\n!!! WARNING {PREFIX} {title}", file=output)
    for line in lines:
        print(f"!!! {line}", file=output)
    print(f"{border}\n", file=output, flush=True)


def check_update(
    update: RefUpdate,
    remote: str,
    repository: Path,
    tools: Mapping[str, Path | None],
    output: TextIO,
) -> bool:
    """Run the checks on the commits of one pushed ref; return whether they passed."""
    commits = new_commits(repository, update, remote)
    if not commits:
        print(f"{PREFIX} {update.local_ref}: no new commit to check.", file=output)
        return True
    print(f"{PREFIX} {update.local_ref}: {len(commits)} new commit(s) to check.", file=output, flush=True)
    passed = True
    pre_commit = tools["pre-commit"]
    if pre_commit is not None:
        if update.local_sha != git(repository, "rev-parse", "HEAD"):
            warn(
                output,
                f"{update.local_ref} isn't the checked-out commit.",
                ("pre-commit checks the files of the working tree, not the files of the pushed commit.",),
            )
        passed = run_pre_commit(pre_commit, repository, commits)
    hadolint = tools["hadolint"]
    if hadolint is not None:
        passed = lint_dockerfiles(hadolint, repository, output) and passed
    betterleaks = tools["betterleaks"]
    if betterleaks is not None:
        passed = scan_secrets(betterleaks, repository, update, remote, output) and passed
    return passed


def main(
    argv: Sequence[str],
    stdin: Iterable[str],
    environ: Mapping[str, str],
    output: TextIO,
) -> int:
    """Check the pushed refs; return 1 when a check fails, which makes git refuse the push."""
    remote = argv[0] if argv else "origin"
    repository = Path(git(Path.cwd(), "rev-parse", "--show-toplevel"))
    updates = [update for update in parse_updates(stdin) if not update.is_deletion]
    if not updates:
        return 0
    search_path = environ.get("PATH")
    tools = {
        "pre-commit": find_pre_commit(repository, Path(environ.get("HOME", "~")).expanduser(), search_path),
        "hadolint": find_on_path("hadolint", search_path),
        "betterleaks": find_on_path("betterleaks", search_path),
    }
    strict = STRICT_MODE_VARIABLE in environ
    refused = "the push is REFUSED (container of the agent, where the tools are expected)."
    if tools["pre-commit"] is None:
        skipped_checks = "the checks of .pre-commit-config.yaml are SKIPPED."
        warn(output, f"pre-commit not found: {refused if strict else skipped_checks}", PRE_COMMIT_HINT)
    if tools["betterleaks"] is None:
        skipped_scan = "the scan for secrets is SKIPPED."
        warn(output, f"betterleaks not found: {refused if strict else skipped_scan}", BETTERLEAKS_HINT)
    if tools["hadolint"] is None:
        skipped_lint = "the lint of the Dockerfiles is SKIPPED."
        warn(output, f"hadolint not found: {refused if strict else skipped_lint}", HADOLINT_HINT)
    passed = True
    for update in updates:
        passed = check_update(update, remote, repository, tools, output) and passed
    skipped = sorted(name for name, tool in tools.items() if tool is None)
    if strict and skipped:
        print(
            f"{PREFIX} missing in the container of the agent: {', '.join(skipped)}: the push is refused.", file=output
        )
        return 1
    if not passed:
        print(f"{PREFIX} a check failed: the push is refused.", file=output)
        return 1
    if skipped:
        print(f"{PREFIX} checks passed, but SKIPPED: {', '.join(skipped)} (see the warnings above).", file=output)
    else:
        print(f"{PREFIX} all checks passed.", file=output)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:], sys.stdin, os.environ, sys.stderr))
