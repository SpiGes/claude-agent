import http.client
import io
import os
import re
import subprocess
import tempfile
import unittest
from collections.abc import Sequence
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

import check_image
from check_image import (
    Output,
    Result,
    ToolCheck,
    VersionCheck,
    check_certificates,
    check_commands,
    check_copied_files,
    check_dotnet_store,
    check_https,
    check_npm_tools,
    check_python_tools,
    check_services,
    check_tool,
    check_user,
    check_variables,
    check_version,
    classify_error,
    expected_versions,
    fake_token,
    installed_npm_packages,
    locked_npm_packages,
    locked_packages,
    main,
    run_command,
    runtime_assembly,
    short,
    tool_checks,
)
from mcp_call import CallError

DOCKERFILE = """ARG GH_VERSION=2.106.0
ARG HELM_VERSION=v3.22.1
FROM node:24.23.0-bookworm-slim@sha256:abc AS node-source
FROM ghcr.io/betterleaks/betterleaks:v1.10.1@sha256:def AS betterleaks-source
FROM hadolint/hadolint:v2.16.1@sha256:456 AS hadolint-source
FROM mcr.microsoft.com/dotnet/sdk:10.0-noble@sha256:123
"""

LOCK = """{
  "packages": {
    "": {"dependencies": {"json5": "2.2.3"}},
    "node_modules/json5": {"version": "2.2.3"},
    "node_modules/other": {"version": "1.0.0"},
    "node_modules/@scope/nested/node_modules/other": {"version": "2.0.0"},
    "node_modules/other-win32": {"version": "1.0.0", "optional": true},
    "node_modules/linked": {"link": true}
  }
}
"""

REQUIREMENTS = """yq==4.4.5 \\
    --hash=sha256:aaa
pyyaml==6.0.3 \\
    --hash=sha256:bbb
    # via yq
"""


def make_repo(root: Path) -> Path:
    repo = root / "repo"
    (repo / "tools/npm").mkdir(parents=True)
    (repo / "tools/python/yq").mkdir(parents=True)
    (repo / "Dockerfile").write_text(DOCKERFILE, encoding="utf-8")
    (repo / "tools/npm/package-lock.json").write_text(LOCK, encoding="utf-8")
    (repo / "tools/python/yq/requirements.txt").write_text(REQUIREMENTS, encoding="utf-8")
    return repo


def make_package(venv: Path, name: str, version: str) -> None:
    folder = venv / "lib/python3.12/site-packages" / f"{name}-{version}.dist-info"
    folder.mkdir(parents=True)
    (folder / "METADATA").write_text(f"Metadata-Version: 2.1\nName: {name}\nVersion: {version}\n", encoding="utf-8")


def make_npm_package(prefix: Path, folder: str, version: str) -> None:
    (prefix / folder).mkdir(parents=True)
    (prefix / folder / "package.json").write_text(f'{{"version": "{version}"}}', encoding="utf-8")


class FakeRunner:
    def __init__(self, outputs: dict[str, Output] | None = None, default: Output | None = None) -> None:
        self.outputs = outputs or {}
        self.default = default or Output(0, "")
        self.commands: list[tuple[str, ...]] = []

    def __call__(self, command: Sequence[str], cwd: Path) -> Output:
        self.commands.append(tuple(command))
        _ = cwd
        return self.outputs.get(command[0], self.default)


class TempTest(unittest.TestCase):
    def setUp(self) -> None:
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)


class HelpersTest(TempTest):
    def test_result_line(self) -> None:
        self.assertEqual(Result("OK", "tool git").line(), "OK   tool git")
        self.assertEqual(Result("FAIL", "user", "root").line(), "FAIL user: root")

    def test_short(self) -> None:
        self.assertEqual(short("\n  first  \nsecond"), "first")
        self.assertEqual(short(""), "no output")
        self.assertEqual(len(short("x" * 500)), check_image.DETAIL_LENGTH)

    def test_run_command(self) -> None:
        output = run_command(["python3", "-c", "import sys; print('out'); print('err', file=sys.stderr)"], self.root)
        self.assertEqual(output, Output(0, "out\nerr\n"))

    def test_run_command_not_found(self) -> None:
        self.assertEqual(run_command(["no-such-command-x"], self.root).code, 127)

    def test_run_command_timeout(self) -> None:
        with mock.patch("subprocess.run", side_effect=subprocess.TimeoutExpired("x", 1)):
            output = run_command(["x"], self.root)
        self.assertEqual(output.code, 124)
        self.assertIn("no answer", output.text)


class VersionsTest(TempTest):
    def test_expected_versions(self) -> None:
        versions = expected_versions(make_repo(self.root))
        self.assertEqual(
            versions,
            {
                "GH_VERSION": "2.106.0",
                "HELM_VERSION": "v3.22.1",
                "NODE_VERSION": "24.23.0",
                "BETTERLEAKS_VERSION": "1.10.1",
                "HADOLINT_VERSION": "2.16.1",
                "DOTNET_SDK_VERSION": "10.0",
                "json5": "2.2.3",
                "yq": "4.4.5",
            },
        )

    def test_expected_versions_of_the_repository(self) -> None:
        versions = expected_versions(check_image.REPOSITORY)
        for check in check_image.VERSION_CHECKS:
            self.assertIn(check.key, versions)
        for _, key in check_image.DOTNET_TOOLS:
            self.assertIn(key, versions)

    def test_check_version(self) -> None:
        check = VersionCheck("gh", "GH_VERSION", ("gh", "--version"), r"gh version (\S+)")
        expected = {"GH_VERSION": "2.106.0"}
        ok = FakeRunner(default=Output(0, "gh version 2.106.0 (2026-11-25)\n"))
        self.assertEqual(check_version(check, expected, ok, self.root), Result("OK", "version gh", "2.106.0"))
        old = FakeRunner(default=Output(0, "gh version 2.105.0 (2026-11-01)\n"))
        self.assertEqual(
            check_version(check, expected, old, self.root), Result("FAIL", "version gh", "2.105.0, expected 2.106.0")
        )
        broken = FakeRunner(default=Output(126, "Permission denied\n"))
        self.assertEqual(
            check_version(check, expected, broken, self.root),
            Result("FAIL", "version gh", "exit code 126: Permission denied"),
        )
        self.assertEqual(
            check_version(check, {}, ok, self.root), Result("FAIL", "version gh", "GH_VERSION not found in the clone")
        )

    def test_check_dotnet_store(self) -> None:
        (self.root / "ilspycmd/11.2.0").mkdir(parents=True)
        self.assertEqual(check_dotnet_store(self.root, "ilspycmd", "11.2.0").status, "OK")
        self.assertEqual(check_dotnet_store(self.root, "ilspycmd", "11.3.0").status, "FAIL")
        (self.root / "ilspycmd/11.3.0").mkdir()
        self.assertEqual(check_dotnet_store(self.root, "ilspycmd", "11.3.0").detail, "11.2.0, 11.3.0, expected 11.3.0")
        self.assertEqual(
            check_dotnet_store(self.root, "dotnet-ef", "10.0.16").detail, "not installed, expected 10.0.16"
        )
        self.assertEqual(check_dotnet_store(self.root, "ilspycmd", None).status, "FAIL")


class ToolsTest(TempTest):
    def test_fake_token(self) -> None:
        token = fake_token()
        self.assertRegex(token, r"^ghp_[A-Za-z0-9]{36}$")
        self.assertNotEqual(token, fake_token())

    def test_runtime_assembly(self) -> None:
        self.assertEqual(runtime_assembly(None), "")
        dotnet = self.root / "dotnet"
        dotnet.write_text("", encoding="utf-8")
        self.assertEqual(runtime_assembly(str(dotnet)), "")
        for version in ("10.0.15", "10.0.16"):
            folder = self.root / "shared/Microsoft.NETCore.App" / version
            folder.mkdir(parents=True)
            (folder / "System.Collections.dll").write_bytes(b"")
        self.assertTrue(runtime_assembly(str(dotnet)).endswith("10.0.16/System.Collections.dll"))

    def test_tool_checks(self) -> None:
        checks = tool_checks("/x/System.Collections.dll", "ghp_token")
        names = [check.name for check in checks]
        self.assertEqual(len(names), len(set(names)))
        by_name = {check.name: check for check in checks}
        self.assertIn("/x/System.Collections.dll", by_name["ilspycmd"].command)
        self.assertIn("ghp_token", str(by_name["betterleaks"].files["leak.txt"]))
        self.assertEqual(by_name["betterleaks"].exit_code, 1)
        self.assertEqual(by_name["hadolint"].exit_code, 1)
        self.assertIn("System.Collections.dll", tool_checks("", "t")[0].command)

    def test_check_tool(self) -> None:
        check = ToolCheck("sample", ("sample",), {"a/f.txt": "text", "b.bin": b"\r\n"}, r"^done$", produces="out.txt")

        def runner(command: Sequence[str], cwd: Path) -> Output:
            _ = command
            self.assertEqual((cwd / "a/f.txt").read_text(encoding="utf-8"), "text")
            self.assertEqual((cwd / "b.bin").read_bytes(), b"\r\n")
            (cwd / "out.txt").write_text("", encoding="utf-8")
            return Output(0, "done\n")

        self.assertEqual(check_tool(check, self.root / "ok", runner), Result("OK", "tool sample"))

    def test_check_tool_failures(self) -> None:
        check = ToolCheck("sample", ("sample",), expect=r"^done$", produces="out.txt")
        failed = check_tool(check, self.root / "1", FakeRunner(default=Output(2, "boom\n")))
        self.assertEqual(failed.detail, "exit code 2, expected 0: boom")
        wrong = check_tool(check, self.root / "2", FakeRunner(default=Output(0, "other\n")))
        self.assertEqual(wrong.detail, "unexpected output: other")
        missing = check_tool(check, self.root / "3", FakeRunner(default=Output(0, "done\n")))
        self.assertEqual(missing.detail, "out.txt wasn't created: done")


class EnvironmentTest(TempTest):
    def test_check_user(self) -> None:
        self.assertEqual(check_user(1000).status, "OK")
        self.assertEqual(check_user(0).status, "FAIL")

    def test_check_commands(self) -> None:
        self.assertEqual(check_commands(lambda command: f"/bin/{command}").status, "OK")
        result = check_commands(lambda command: None if command == "mcp-call" else command)
        self.assertEqual(result, Result("FAIL", "commands", "missing: mcp-call"))

    def test_check_variables(self) -> None:
        file = self.root / "ca.crt"
        file.write_text("", encoding="utf-8")
        environ = {
            "PUPPETEER_CACHE_DIR": str(self.root),
            "NODE_EXTRA_CA_CERTS": str(file),
            "SSL_CERT_FILE": str(file),
            "REQUESTS_CA_BUNDLE": str(file),
        }
        self.assertEqual(check_variables(environ).status, "OK")
        result = check_variables({**environ, "PUPPETEER_CACHE_DIR": str(file), "SSL_CERT_FILE": ""})
        self.assertEqual(
            result.detail, "PUPPETEER_CACHE_DIR isn't an existing folder; SSL_CERT_FILE isn't an existing file"
        )

    def test_check_certificates(self) -> None:
        bundle = self.root / "bundle.crt"
        self.assertEqual(check_certificates(self.root, bundle).detail, f"{bundle} not found")
        lines: list[str] = []
        for index, name in enumerate(check_image.CERTIFICATES):
            pem = f"-----BEGIN CERTIFICATE-----\nBODY{index}\n-----END CERTIFICATE-----\n"
            (self.root / name).write_text(pem, encoding="utf-8")
            lines.append(pem)
        bundle.write_text("".join(lines[:2]), encoding="utf-8")
        result = check_certificates(self.root, bundle)
        self.assertEqual(result, Result("FAIL", "certificates", f"not in the CA bundle: {check_image.CERTIFICATES[2]}"))
        bundle.write_text("".join(lines), encoding="utf-8")
        self.assertEqual(check_certificates(self.root, bundle).status, "OK")

    def test_fetch_status(self) -> None:
        response = mock.MagicMock()
        response.__enter__.return_value.status = 200
        with mock.patch("urllib.request.urlopen", return_value=response) as urlopen:
            self.assertEqual(check_image.fetch_status("https://example.invalid/"), 200)
        urlopen.assert_called_once_with("https://example.invalid/", timeout=check_image.HTTP_TIMEOUT_SECONDS)

    def test_check_https(self) -> None:
        statuses = {check_image.HTTPS_URLS[0]: 200, check_image.HTTPS_URLS[1]: 503}

        def fetch(url: str) -> int:
            return statuses[url]

        results = list(check_https(fetch, FakeRunner(default=Output(0, "status 200\n")), self.root))
        self.assertEqual([result.status for result in results], ["OK", "FAIL", "OK"])

        def unreachable(url: str) -> int:
            message = f"{url} unreachable"
            raise OSError(message)

        results = list(check_https(unreachable, FakeRunner(default=Output(0, "ECONNREFUSED\n")), self.root))
        self.assertEqual([result.status for result in results], ["FAIL", "FAIL", "FAIL"])
        self.assertIn("unreachable", results[0].detail)


class ContentTest(TempTest):
    def test_check_copied_files(self) -> None:
        repo, image = self.root / "repo", self.root / "image"
        (repo / "hooks").mkdir(parents=True)
        (image / "usr/local/bin").mkdir(parents=True)
        (repo / "hooks/a").write_bytes(b"one")
        (image / "usr/local/bin/a").write_bytes(b"one")
        files = (("hooks/a", "/usr/local/bin/a"),)
        self.assertEqual(
            check_copied_files(repo, files, image), Result("OK", "copied files", "1 files as in the clone")
        )
        (image / "usr/local/bin/a").write_bytes(b"two")
        result = check_copied_files(repo, (*files, ("hooks/a", "/usr/local/bin/missing")), image)
        self.assertEqual(result.status, "FAIL")
        self.assertIn("hooks/a, hooks/a", result.detail)

    def test_copied_files_of_the_repository(self) -> None:
        for source, _ in check_image.COPIED_FILES:
            self.assertTrue((check_image.REPOSITORY / source).is_file(), source)

    def test_copied_files_match_the_dockerfile(self) -> None:
        # Every COPY of a file of the clone into the image, except the locks copied to /tmp for the install only.
        dockerfile = (check_image.REPOSITORY / "Dockerfile").read_text(encoding="utf-8")
        copied: set[tuple[str, str]] = set()
        for line in dockerfile.splitlines():
            words = [word for word in line.split() if not word.startswith("--chmod=")]
            if not words or words[0] != "COPY" or any(word.startswith("--from=") for word in words):
                continue
            *sources, target = words[1:]
            if target.startswith("/tmp/"):
                continue
            copied |= {(source, target + Path(source).name if target.endswith("/") else target) for source in sources}
        self.assertEqual(copied, set(check_image.COPIED_FILES))

    def test_locked_packages(self) -> None:
        repo = make_repo(self.root)
        self.assertEqual(locked_packages(repo / "tools/python/yq/requirements.txt"), {"yq==4.4.5", "pyyaml==6.0.3"})

    def test_check_python_tools(self) -> None:
        repo, opt = make_repo(self.root), self.root / "opt"
        make_package(opt / "yq", "yq", "4.4.5")
        make_package(opt / "yq", "PyYAML", "6.0.3")
        self.assertEqual(
            list(check_python_tools(repo, opt)), [Result("OK", "packages yq", "2 packages as in the lock")]
        )
        make_package(opt / "yq", "Extra_Package", "1.0")
        (result,) = check_python_tools(repo, opt)
        self.assertEqual(result.status, "FAIL")
        self.assertIn("+extra-package==1.0", result.detail)
        (result,) = check_python_tools(repo, self.root / "empty")
        self.assertIn("-pyyaml==6.0.3, -yq==4.4.5", result.detail)

    def test_locked_npm_packages(self) -> None:
        repo = make_repo(self.root)
        self.assertEqual(
            locked_npm_packages(repo / "tools/npm/package-lock.json"),
            {
                "node_modules/json5": ("2.2.3", False),
                "node_modules/other": ("1.0.0", False),
                "node_modules/@scope/nested/node_modules/other": ("2.0.0", False),
                "node_modules/other-win32": ("1.0.0", True),
            },
        )

    def test_installed_npm_packages(self) -> None:
        prefix = self.root / "prefix"
        make_npm_package(prefix, "node_modules/json5", "2.2.3")
        make_npm_package(prefix, "node_modules/@scope/nested/node_modules/other", "2.0.0")
        make_npm_package(prefix, "node_modules/json5/lib", "0.0.0")
        make_npm_package(prefix, "node_modules/.bin", "0.0.0")
        self.assertEqual(
            installed_npm_packages(prefix),
            {"node_modules/json5": "2.2.3", "node_modules/@scope/nested/node_modules/other": "2.0.0"},
        )

    def test_check_npm_tools(self) -> None:
        repo, prefix = make_repo(self.root), self.root / "prefix"
        make_npm_package(prefix, "node_modules/json5", "2.2.3")
        make_npm_package(prefix, "node_modules/other", "1.0.0")
        make_npm_package(prefix, "node_modules/@scope/nested/node_modules/other", "2.0.0")
        self.assertEqual(check_npm_tools(repo, prefix), Result("OK", "packages npm", "3 packages as in the lock"))
        (prefix / "node_modules/json5/package.json").write_text('{"version": "2.2.4"}', encoding="utf-8")
        make_npm_package(prefix, "node_modules/extra", "1.0.0")
        result = check_npm_tools(repo, prefix)
        self.assertEqual(result.status, "FAIL")
        self.assertIn("+extra@1.0.0", result.detail)
        self.assertIn("~json5@2.2.3->2.2.4", result.detail)
        result = check_npm_tools(repo, self.root / "empty")
        self.assertIn("-@scope/nested/node_modules/other@2.0.0, -json5@2.2.3, -other@1.0.0", result.detail)
        self.assertNotIn("other-win32", result.detail)


class ServicesTest(unittest.TestCase):
    def test_classify_error(self) -> None:
        closed = classify_error("MCP gateway: group 'jira' is closed: run `claude_secret allow jira` on the host", "c")
        self.assertEqual(closed.status, "SKIP")
        refused = classify_error("HTTP Error 401: Unauthorized", "c")
        self.assertEqual(refused.status, "FAIL")
        self.assertIn("token", refused.detail)
        self.assertEqual(classify_error("connection refused", "c"), Result("FAIL", "c", "connection refused"))

    def test_check_services(self) -> None:
        def lister(gateway: str, server: str) -> int:
            self.assertEqual(gateway, "http://gateway")
            if server == "devops":
                message = "group 'devops' is closed"
                raise CallError(message)
            if server == "sas":
                status_line = "garbage"
                raise http.client.BadStatusLine(status_line)
            return 0 if server == "oracle" else 3

        calls: list[str] = []

        def caller(gateway: str, server: str, tool: str, arguments: dict[str, object]) -> tuple[bool, str]:
            _ = gateway, arguments
            calls.append(tool)
            if server == "jira":
                return True, "401 Unauthorized"
            if server == "confluence":
                message = "group 'confluence' is closed"
                raise CallError(message)
            return False, "secret result"

        results = list(check_services("http://gateway", lister, caller))
        statuses = {result.name: result.status for result in results}
        self.assertEqual(
            statuses,
            {
                "service devops tools/list": "SKIP",
                "service jira tools/list": "OK",
                "service jira jira_get_all_projects": "FAIL",
                "service confluence tools/list": "OK",
                "service confluence confluence_search": "SKIP",
                "service keycloak tools/list": "OK",
                "service keycloak keycloak_profiles": "OK",
                "service sas tools/list": "FAIL",
                "service oracle tools/list": "FAIL",
                "service oracle oracle_query": "OK",
            },
        )
        self.assertNotIn("devops_work_item_type_get", calls)
        self.assertFalse(any("secret result" in result.line() for result in results))

    def test_servers_match_launch(self) -> None:
        launch = (check_image.REPOSITORY / "launch.sh").read_text(encoding="utf-8")
        match = re.search(r'^export AGENT_MCP_SERVERS="([^"]*)"', launch, re.MULTILINE)
        self.assertIsNotNone(match)
        self.assertEqual(tuple(match.group(1).split()) if match else (), check_image.SERVERS)

    def test_list_tools(self) -> None:
        with mock.patch("mcp_call.Session") as session_class:
            session = session_class.return_value
            session.request.side_effect = [{}, {"tools": [{"name": "a"}, {"name": "b"}]}]
            self.assertEqual(check_image.list_tools("http://gateway", "sas"), 2)
            session.close.assert_called_once_with()
            session.request.side_effect = [{}, {}]
            self.assertEqual(check_image.list_tools("http://gateway", "sas"), 0)

    def test_call_tool(self) -> None:
        with mock.patch("mcp_call.call", return_value=(False, "text")) as call:
            self.assertEqual(check_image.call_tool("http://gateway", "jira", "jira_x", {}), (False, "text"))
        call.assert_called_once_with("http://gateway", "jira", "jira_x", {}, check_image.HTTP_TIMEOUT_SECONDS)


class MainTest(TempTest):
    def run_main(self, *argv: str) -> tuple[int, str]:
        output = io.StringIO()
        runner = FakeRunner(default=Output(0, ""))
        with redirect_stdout(output):
            code = main(["--repo", str(make_repo(self.root)), *argv], runner)
        return code, output.getvalue()

    def test_main_offline(self) -> None:
        code, text = self.run_main("--offline")
        self.assertEqual(code, 1)
        self.assertIn("SKIP https: --offline", text)
        self.assertIn("SKIP services: run with --services in the started agent", text)
        self.assertRegex(text, r"\n\d+ OK, \d+ FAIL, \d+ SKIP\n$")

    def test_main_online_with_services(self) -> None:
        with (
            mock.patch.object(check_image, "fetch_status", return_value=200),
            mock.patch.object(check_image, "list_tools", return_value=1),
            mock.patch.object(check_image, "call_tool", return_value=(False, "")),
            mock.patch.dict(os.environ, {"MCP_GATEWAY_URL": "http://gateway"}),
        ):
            _, text = self.run_main("--services")
        self.assertIn("OK   https python", text)
        self.assertIn("OK   service sas tools/list: 1 tools", text)


if __name__ == "__main__":
    unittest.main()
