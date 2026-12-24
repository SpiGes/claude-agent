#!/usr/bin/env python3
"""Checks that a rebuilt agent image works (see README, "Image check").

Run in the container of the agent, as its user, from a clone of the repository:
    python3 scripts/check_image.py [--repo <clone>] [--offline] [--services]

- versions: each pinned tool reports the version of the Dockerfile and of the locks of the clone
- tools: each tool does its job on small sample files, in a temporary folder
- environment: user, commands of the image, variables, certificates, HTTPS (not with --offline)
- content: the files that the Dockerfile copies into the image, and the packages of the npm and Python tools, are the
  ones of the clone (an image built from another branch, or not rebuilt, differs)
- services (--services): each MCP server lists its tools through the gateway, and answers one read-only call when its
  group is open (a closed group is skipped)

One line per check: OK, FAIL or SKIP; the exit code is 1 when a check fails. The result of an MCP call is never
printed, only whether it succeeded. Uses the standard library only.
"""

import argparse
import http.client
import json
import os
import re
import secrets
import shutil
import string
import subprocess  # nosec B404  # the tools of the image, with a list of arguments
import sys
import tempfile
import urllib.request
from collections.abc import Callable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Final, cast

REPOSITORY: Final = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPOSITORY / "broker"))

import mcp_call  # noqa: E402  # broker/mcp_call.py of the same clone, found through the path set above

TIMEOUT_SECONDS: Final = 300
HTTP_TIMEOUT_SECONDS: Final = 30
DETAIL_LENGTH: Final = 200
DOTNET_STORE: Final = Path("/opt/dotnet-tools/.store")
CA_FOLDER: Final = Path("/usr/local/share/ca-certificates")
CA_BUNDLE: Final = Path("/etc/ssl/certs/ca-certificates.crt")
GATEWAY: Final = "http://claude-gateway:8090"

# Versions read from the FROM lines of the Dockerfile, in addition to its `ARG <NAME>_VERSION=` lines.
FROM_PATTERNS: Final[Mapping[str, str]] = {
    "NODE_VERSION": r"^FROM node:([\d.]+)-",
    "BETTERLEAKS_VERSION": r"^FROM ghcr\.io/betterleaks/betterleaks:v([\d.]+)@",
    "HADOLINT_VERSION": r"^FROM hadolint/hadolint:v([\d.]+)@",
    "DOTNET_SDK_VERSION": r"^FROM mcr\.microsoft\.com/dotnet/sdk:([\d.]+)-",
}

# Files that the Dockerfile copies into the agent image: (file of the clone, file of the image).
COPIED_FILES: Final = (
    ("certs/bit-proxy-ca.pem", "/usr/local/share/ca-certificates/bit-proxy-ca.crt"),
    ("certs/nexus-ca.pem", "/usr/local/share/ca-certificates/nexus-ca.crt"),
    ("certs/swissgov-root.cer", "/usr/local/share/ca-certificates/swissgov-root.crt"),
    ("tools/npm/package.json", "/opt/agent-tools/package.json"),
    ("tools/npm/package-lock.json", "/opt/agent-tools/package-lock.json"),
    ("notifications/agent-notify", "/usr/local/bin/agent-notify"),
    ("hooks/agent-memory-sync", "/usr/local/bin/agent-memory-sync"),
    ("hooks/agent-memory-guard", "/usr/local/bin/agent-memory-guard"),
    ("broker/git_credential_broker.py", "/opt/claude-agent/broker/git_credential_broker.py"),
    ("broker/mcp_call.py", "/opt/claude-agent/broker/mcp_call.py"),
    ("broker/gh", "/usr/local/bin/gh"),
    ("entrypoint.sh", "/usr/local/bin/entrypoint.sh"),
)

# Added to a difference between the image and the clone.
REBUILD_HINT: Final = " (agent image not rebuilt, or built from another branch)"

# Python tools of the agent image: one virtual environment per folder of tools/python.
PYTHON_TOOLS_ROOT: Final = Path("/opt")

# npm tools of the agent image, installed with npm ci from tools/npm/package-lock.json.
NPM_TOOLS_PREFIX: Final = Path("/opt/agent-tools")

# Folder of an installed npm package, as written in the keys of package-lock.json: node_modules/<name> or
# node_modules/@<scope>/<name>, nested under the node_modules folder of another package.
NPM_PACKAGE_FOLDER: Final = re.compile(r"node_modules/(@[^/]+/)?[^/@.][^/]*(/node_modules/(@[^/]+/)?[^/@.][^/]*)*")

COMMANDS: Final = ("agent-notify", "agent-memory-sync", "agent-memory-guard", "mcp-call", "git-credential-broker")
CERTIFICATES: Final = ("bit-proxy-ca.crt", "nexus-ca.crt", "swissgov-root.crt")
HTTPS_URLS: Final = ("https://registry.npmjs.org/-/ping", "https://pypi.org/simple/pip/")

# MCP servers of the gateway (AGENT_MCP_SERVERS of launch.sh), and one read-only call per server. A server without a
# call (sas: every tool reads or writes on the SAS server) is only checked by the list of its tools.
SERVERS: Final = ("devops", "jira", "confluence", "keycloak", "sas", "oracle")
READ_CALLS: Final[Mapping[str, tuple[str, dict[str, object]]]] = {
    "devops": ("devops_work_item_type_get", {"type": "Bug"}),
    "jira": ("jira_get_all_projects", {}),
    "confluence": ("confluence_search", {"query": "type = space", "limit": 1}),
    "keycloak": ("keycloak_profiles", {}),
    "oracle": ("oracle_query", {"environment": "ref", "sql": "SELECT 1 FROM DUAL", "max_rows": 1}),
}


@dataclass(frozen=True)
class Result:
    """The outcome of one check."""

    status: str
    name: str
    detail: str = ""

    def line(self) -> str:
        """Return the line printed for the check."""
        return f"{self.status:<4} {self.name}" + (f": {self.detail}" if self.detail else "")


@dataclass(frozen=True)
class Output:
    """Exit code and output (stdout, then stderr) of a command."""

    code: int
    text: str


Runner = Callable[[Sequence[str], Path], Output]


def run_command(command: Sequence[str], cwd: Path) -> Output:
    """Run a command without a shell, and return its exit code and output."""
    env = {**os.environ, "SEMGREP_ENABLE_VERSION_CHECK": "0"}
    try:
        completed = subprocess.run(  # noqa: S603  # nosec B603  # fixed commands of this script, no shell
            list(command),
            cwd=cwd,
            env=env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=TIMEOUT_SECONDS,
            check=False,
        )
    except FileNotFoundError:
        return Output(127, f"{command[0]}: command not found")
    except subprocess.TimeoutExpired:
        return Output(124, f"{command[0]}: no answer after {TIMEOUT_SECONDS} s")
    return Output(completed.returncode, completed.stdout + completed.stderr)


def short(text: str) -> str:
    """Return the first non-empty line of a text, shortened."""
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    return lines[0][:DETAIL_LENGTH] if lines else "no output"


# --- Versions ------------------------------------------------------------------------------------------------------


def expected_versions(repo: Path) -> dict[str, str]:
    """Return the versions of the clone: ARG and FROM lines of the Dockerfile, npm lock, Python locks of tools/."""
    dockerfile = (repo / "Dockerfile").read_text(encoding="utf-8")
    versions = dict(re.findall(r"^ARG (\w+_VERSION)=(\S+)$", dockerfile, re.MULTILINE))
    for key, pattern in FROM_PATTERNS.items():
        match = re.search(pattern, dockerfile, re.MULTILINE)
        if match:
            versions[key] = match.group(1)
    lock = cast(
        "dict[str, dict[str, dict[str, object]]]",
        json.loads((repo / "tools/npm/package-lock.json").read_text(encoding="utf-8")),
    )
    packages = lock["packages"]
    for name in cast("dict[str, str]", packages[""].get("dependencies", {})):
        versions[name] = str(packages[f"node_modules/{name}"]["version"])
    for requirements in sorted((repo / "tools/python").glob("*/requirements.txt")):
        tool = requirements.parent.name
        match = re.search(rf"^{re.escape(tool)}==(\S+)", requirements.read_text(encoding="utf-8"), re.MULTILINE)
        if match:
            versions[tool] = match.group(1)
    return versions


@dataclass(frozen=True)
class VersionCheck:
    """A command that prints the version of a tool; the first group of the pattern is the version."""

    name: str
    key: str
    command: tuple[str, ...]
    pattern: str


VERSION_CHECKS: Final = (
    VersionCheck("gh", "GH_VERSION", ("gh", "--version"), r"gh version (\S+)"),
    VersionCheck("helm", "HELM_VERSION", ("helm", "version", "--short"), r"^(v[\d.]+)"),
    VersionCheck("sass", "DART_SASS_VERSION", ("sass", "--version"), r"^([\d.]+)"),
    VersionCheck("ilspycmd", "ILSPYCMD_VERSION", ("ilspycmd", "--version"), r"^ilspycmd: (\S+)"),
    VersionCheck("dotnet-ef", "DOTNET_EF_VERSION", ("dotnet-ef", "--version"), r"^(\d+\.\d+\.\d+)\s*$"),
    VersionCheck("dotnet SDK", "DOTNET_SDK_VERSION", ("dotnet", "--version"), r"^(\d+\.\d+)\.\d+"),
    VersionCheck("node", "NODE_VERSION", ("node", "--version"), r"^v(\S+)"),
    VersionCheck("betterleaks", "BETTERLEAKS_VERSION", ("betterleaks", "version"), r"^([\d.]+)"),
    VersionCheck("hadolint", "HADOLINT_VERSION", ("hadolint", "--version"), r"Haskell Dockerfile Linter ([\d.]+)"),
    VersionCheck("yq", "yq", ("yq", "--version"), r"^yq (\S+)"),
    VersionCheck("semgrep", "semgrep", ("semgrep", "--version"), r"^(\d+\.\d+\.\d+)\s*$"),
    VersionCheck("ast-grep", "@ast-grep/cli", ("ast-grep", "--version"), r"^ast-grep (\S+)"),
    VersionCheck("mmdc", "@mermaid-js/mermaid-cli", ("mmdc", "--version"), r"^([\d.]+)"),
    VersionCheck("json5", "json5", ("json5", "--version"), r"^([\d.]+)"),
)

# .NET tools: the store of the image holds one folder per installed version.
DOTNET_TOOLS: Final = (
    ("dotnet-reportgenerator-globaltool", "REPORTGENERATOR_VERSION"),
    ("ilspycmd", "ILSPYCMD_VERSION"),
    ("dotnet-ef", "DOTNET_EF_VERSION"),
)


def check_version(check: VersionCheck, expected: Mapping[str, str], runner: Runner, cwd: Path) -> Result:
    """Compare the version printed by a tool with the version of the clone."""
    name = f"version {check.name}"
    wanted = expected.get(check.key)
    if wanted is None:
        return Result("FAIL", name, f"{check.key} not found in the clone")
    output = runner(check.command, cwd)
    match = re.search(check.pattern, output.text, re.MULTILINE)
    if output.code != 0 or not match:
        return Result("FAIL", name, f"exit code {output.code}: {short(output.text)}")
    found = match.group(1)
    if found != wanted:
        return Result("FAIL", name, f"{found}, expected {wanted}")
    return Result("OK", name, found)


def check_dotnet_store(store: Path, tool: str, wanted: str | None) -> Result:
    """Check that the store of the .NET tools holds the expected version of a tool, and only this one."""
    name = f"version {tool} (store)"
    folder = store / tool
    found = sorted(path.name for path in folder.iterdir()) if folder.is_dir() else []
    if wanted is None or found != [wanted]:
        return Result("FAIL", name, f"{', '.join(found) or 'not installed'}, expected {wanted}")
    return Result("OK", name, wanted)


# --- Tools ---------------------------------------------------------------------------------------------------------


def fake_token() -> str:
    """Return a token with the shape of a GitHub token, random, for the check of betterleaks."""
    alphabet = string.ascii_letters + string.digits
    return "ghp_" + "".join(secrets.choice(alphabet) for _ in range(36))


@dataclass(frozen=True)
class ToolCheck:
    """A tool run on sample files in its own folder; its output must match `expect`, and `produces` must exist."""

    name: str
    command: tuple[str, ...]
    files: Mapping[str, str | bytes] = field(default_factory=dict[str, str | bytes])
    expect: str = ""
    exit_code: int = 0
    produces: str = ""


COBERTURA: Final = """<?xml version="1.0"?>
<coverage line-rate="1" branch-rate="1" version="1" timestamp="0" lines-covered="1" lines-valid="1"
  branches-covered="0" branches-valid="0">
  <sources><source>.</source></sources>
  <packages><package name="Sample" line-rate="1" branch-rate="1"><classes>
    <class name="Sample.A" filename="A.cs" line-rate="1" branch-rate="1"><methods/>
      <lines><line number="1" hits="1" branch="false"/></lines></class>
  </classes></package></packages>
</coverage>
"""

SEMGREP_RULE: Final = """rules:
  - id: image-check-eval
    languages: [python]
    message: eval
    severity: WARNING
    pattern: eval(...)
"""


def runtime_assembly(dotnet: str | None) -> str:
    """Return the path of System.Collections.dll of the newest .NET runtime, or an empty string."""
    if dotnet is None:
        return ""
    found = sorted(Path(dotnet).resolve().parent.glob("shared/Microsoft.NETCore.App/*/System.Collections.dll"))
    return str(found[-1]) if found else ""


def tool_checks(assembly: str, token: str) -> list[ToolCheck]:
    """Return the checks of the tools; `assembly` is a .dll for ilspycmd, `token` a fake secret for betterleaks."""
    crlf = b"first\r\nsecond\r\n"
    return [
        ToolCheck("ilspycmd", ("ilspycmd", "-l", "c", assembly or "System.Collections.dll"), expect=r"Class System\."),
        ToolCheck(
            "reportgenerator",
            ("reportgenerator", "-reports:coverage.xml", "-targetdir:report", "-reporttypes:TextSummary"),
            {"coverage.xml": COBERTURA},
            produces="report/Summary.txt",
        ),
        ToolCheck(
            "helm",
            ("helm", "template", "sample", "chart"),
            {
                "chart/Chart.yaml": "apiVersion: v2\nname: sample\nversion: 0.1.0\n",
                "chart/values.yaml": "greeting: helm-ok\n",
                "chart/templates/configmap.yaml": (
                    "apiVersion: v1\nkind: ConfigMap\nmetadata:\n  name: sample\ndata:\n"
                    "  greeting: {{ .Values.greeting }}\n"
                ),
            },
            expect=r"greeting: helm-ok",
        ),
        ToolCheck(
            "sass", ("sass", "--no-source-map", "a.scss"), {"a.scss": "$c: red;\na { color: $c; }\n"}, r"color: red"
        ),
        ToolCheck(
            "mmdc",
            ("mmdc", "-i", "diagram.mmd", "-o", "diagram.png", "-p", "puppeteer.json"),
            {"diagram.mmd": "graph TD\n  A --> B\n", "puppeteer.json": '{ "args": ["--no-sandbox"] }\n'},
            produces="diagram.png",
        ),
        ToolCheck("yq", ("yq", "-r", ".a.b", "f.yaml"), {"f.yaml": "a:\n  b: yq-ok\n"}, r"^yq-ok$"),
        ToolCheck("xq", ("xq", "-r", ".a.b", "f.xml"), {"f.xml": "<a><b>xq-ok</b></a>\n"}, r"^xq-ok$"),
        ToolCheck("tomlq", ("tomlq", "-r", ".a.b", "f.toml"), {"f.toml": '[a]\nb = "tomlq-ok"\n'}, r"^tomlq-ok$"),
        ToolCheck("jq", ("jq", "-r", ".a", "f.json"), {"f.json": '{"a": "jq-ok"}\n'}, r"^jq-ok$"),
        ToolCheck("json5", ("json5", "f.json5"), {"f.json5": "// comment\n{a: 'json5-ok',}\n"}, r'"a":\s*"json5-ok"'),
        ToolCheck(
            "ast-grep",
            ("ast-grep", "run", "--lang", "csharp", "-p", "Console.WriteLine($A)", "f.cs"),
            {"f.cs": "class A { void M() { Console.WriteLine(1); } }\n"},
            r"Console\.WriteLine\(1\)",
        ),
        ToolCheck(
            "semgrep",
            ("semgrep", "scan", "--metrics=off", "--disable-version-check", "--config", "rule.yaml", "--json", "f.py"),
            {"rule.yaml": SEMGREP_RULE, "f.py": "eval(input())\n"},
            r'"check_id":\s*"[^"]*image-check-eval"',
        ),
        ToolCheck(
            "betterleaks",
            ("betterleaks", "dir", "leak.txt", "--redact", "--no-banner"),
            {"leak.txt": f'token = "{token}"\n'},
            expect=r"leaks found: 1",
            exit_code=1,
        ),
        ToolCheck(
            "hadolint",
            ("hadolint", "--no-color", "Dockerfile"),
            {"Dockerfile": "FROM ubuntu\n"},
            expect=r"DL3006",
            exit_code=1,
        ),
        ToolCheck("git", ("git", "init", "sample"), expect=r"Initialized empty Git repository"),
        ToolCheck("fd", ("fd", "needle"), {"needle-fd.txt": ""}, r"needle-fd\.txt"),
        ToolCheck("rg", ("rg", "-n", "rg-ok", "f.txt"), {"f.txt": "rg-ok\n"}, r"^1:rg-ok$"),
        ToolCheck(
            "xmlstarlet",
            ("xmlstarlet", "sel", "-t", "-v", "/a/b", "f.xml"),
            {"f.xml": "<a><b>xml-ok</b></a>\n"},
            r"xml-ok",
        ),
        ToolCheck("file", ("file", "crlf.txt"), {"crlf.txt": crlf}, r"CRLF"),
        ToolCheck("dos2unix", ("dos2unix", "-n", "crlf.txt", "lf.txt"), {"crlf.txt": crlf}, produces="lf.txt"),
        ToolCheck("xxd", ("xxd", "-l", "4", "crlf.txt"), {"crlf.txt": crlf}, r"^00000000: "),
        ToolCheck("tree", ("tree", "-L", "1", "."), {"f.txt": ""}, r"\d+ director"),
        ToolCheck(
            "python",
            (sys.executable, "-I", "-c", "import openpyxl, yaml; print('python-ok')"),
            expect=r"^python-ok$",
        ),
        ToolCheck("node", ("node", "-e", "console.log('node-ok')"), expect=r"^node-ok$"),
        ToolCheck("npm", ("npm", "--version"), expect=r"^\d+\.\d+\.\d+"),
        ToolCheck("claude", ("claude", "--version"), expect=r"Claude Code"),
    ]


def check_tool(check: ToolCheck, folder: Path, runner: Runner) -> Result:
    """Write the sample files of a check in its folder, run the tool, and check its outcome."""
    name = f"tool {check.name}"
    folder.mkdir(parents=True)
    for relative, content in check.files.items():
        path = folder / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        if isinstance(content, bytes):
            path.write_bytes(content)
        else:
            path.write_text(content, encoding="utf-8")
    output = runner(check.command, folder)
    if output.code != check.exit_code:
        return Result("FAIL", name, f"exit code {output.code}, expected {check.exit_code}: {short(output.text)}")
    if check.expect and not re.search(check.expect, output.text, re.MULTILINE):
        return Result("FAIL", name, f"unexpected output: {short(output.text)}")
    if check.produces and not (folder / check.produces).is_file():
        return Result("FAIL", name, f"{check.produces} wasn't created: {short(output.text)}")
    return Result("OK", name)


# --- Environment ---------------------------------------------------------------------------------------------------


def check_user(uid: int) -> Result:
    """Check that the script runs as the user of the agent, not as root."""
    if uid == 0:
        return Result("FAIL", "user", "run as the user of the agent, not as root: the permissions aren't checked")
    return Result("OK", "user", f"uid {uid}")


def check_commands(which: Callable[[str], str | None]) -> Result:
    """Check that the commands of the image are on the PATH."""
    missing = [command for command in COMMANDS if which(command) is None]
    if missing:
        return Result("FAIL", "commands", "missing: " + ", ".join(missing))
    return Result("OK", "commands", ", ".join(COMMANDS))


def check_variables(environ: Mapping[str, str]) -> Result:
    """Check the variables of the image that point to a file or a folder."""
    problems: list[str] = []
    for variable, kind in (
        ("PUPPETEER_CACHE_DIR", "folder"),
        ("NODE_EXTRA_CA_CERTS", "file"),
        ("SSL_CERT_FILE", "file"),
        ("REQUESTS_CA_BUNDLE", "file"),
    ):
        value = environ.get(variable)
        path = Path(value) if value else None
        if path is None or not (path.is_dir() if kind == "folder" else path.is_file()):
            problems.append(f"{variable} isn't an existing {kind}")
    if problems:
        return Result("FAIL", "variables", "; ".join(problems))
    return Result("OK", "variables")


def check_certificates(folder: Path, bundle: Path) -> Result:
    """Check that the certificates of the repository are in the CA bundle of the system."""
    if not bundle.is_file():
        return Result("FAIL", "certificates", f"{bundle} not found")
    content = bundle.read_text(encoding="utf-8", errors="replace")
    missing: list[str] = []
    for name in CERTIFICATES:
        path = folder / name
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines() if path.is_file() else []
        body = [line.strip() for line in lines if line.strip() and not line.startswith("-----")]
        if not body or body[0] not in content:
            missing.append(name)
    if missing:
        return Result("FAIL", "certificates", "not in the CA bundle: " + ", ".join(missing))
    return Result("OK", "certificates", ", ".join(CERTIFICATES))


def fetch_status(url: str) -> int:
    """Return the HTTP status of a GET of a fixed https URL, with the CA bundle of the system."""
    # S310, B310: only the fixed https URLs of HTTPS_URLS are opened.
    with urllib.request.urlopen(url, timeout=HTTP_TIMEOUT_SECONDS) as response:  # noqa: S310  # nosec B310
        return int(response.status)


def check_https(fetch: Callable[[str], int], runner: Runner, cwd: Path) -> Iterator[Result]:
    """Check HTTPS from Python (CA bundle of the system) and from Node.js (NODE_EXTRA_CA_CERTS)."""
    for url in HTTPS_URLS:
        try:
            status = fetch(url)
        except OSError as error:
            yield Result("FAIL", f"https python {url}", str(error)[:DETAIL_LENGTH])
            continue
        yield Result("OK" if status == 200 else "FAIL", f"https python {url}", f"status {status}")  # noqa: PLR2004
    script = f"fetch('{HTTPS_URLS[0]}').then(r => console.log('status', r.status), e => console.log(e.cause ?? e))"
    output = runner(("node", "-e", script), cwd)
    node_status = "OK" if output.code == 0 and "status 200" in output.text else "FAIL"
    yield Result(node_status, f"https node {HTTPS_URLS[0]}", short(output.text))


# --- Content -------------------------------------------------------------------------------------------------------


def check_copied_files(repo: Path, files: Sequence[tuple[str, str]], image_root: Path = Path("/")) -> Result:
    """Check that the files copied by the Dockerfile are the ones of the clone."""
    differ: list[str] = []
    for source, target in files:
        copied = image_root / target.lstrip("/")
        original = repo / source
        if not (copied.is_file() and original.is_file()) or copied.read_bytes() != original.read_bytes():
            differ.append(source)
    if differ:
        return Result("FAIL", "copied files", "differ from the clone: " + ", ".join(differ) + REBUILD_HINT)
    return Result("OK", "copied files", f"{len(files)} files as in the clone")


def normalize(name: str) -> str:
    """Normalize the name of a Python package (PEP 503)."""
    return re.sub(r"[-_.]+", "-", name).lower()


def installed_packages(venv: Path) -> set[str]:
    """Return the packages of a virtual environment, as `name==version`, from the metadata of each package."""
    packages: set[str] = set()
    for metadata in venv.glob("lib/python3*/site-packages/*.dist-info/METADATA"):
        fields = dict(
            line.split(": ", 1)
            for line in metadata.read_text(encoding="utf-8", errors="replace").splitlines()
            if line.startswith(("Name: ", "Version: "))
        )
        if "Name" in fields and "Version" in fields:
            packages.add(f"{normalize(fields['Name'])}=={fields['Version']}")
    return packages


def locked_packages(requirements: Path) -> set[str]:
    """Return the packages of a lock, as `name==version`."""
    text = requirements.read_text(encoding="utf-8")
    return {f"{normalize(name)}=={version}" for name, version in re.findall(r"^([\w.-]+)==(\S+)", text, re.MULTILINE)}


def check_python_tools(repo: Path, root: Path) -> Iterator[Result]:
    """Check that the virtual environment of each Python tool holds exactly the packages of its lock."""
    for requirements in sorted((repo / "tools/python").glob("*/requirements.txt")):
        tool = requirements.parent.name
        name = f"packages {tool}"
        locked, installed = locked_packages(requirements), installed_packages(root / tool)
        if locked == installed:
            yield Result("OK", name, f"{len(locked)} packages as in the lock")
            continue
        changes = [f"-{package}" for package in sorted(locked - installed)]
        changes += [f"+{package}" for package in sorted(installed - locked)]
        yield Result("FAIL", name, "differ from the lock: " + ", ".join(changes)[:DETAIL_LENGTH] + REBUILD_HINT)


def locked_npm_packages(lock: Path) -> dict[str, tuple[str, bool]]:
    """Return the packages of an npm lock: folder -> (version, may be absent).

    A package for another platform (optional) or for development only (omitted by npm ci --omit=dev) may be absent.
    """
    entries = cast("dict[str, dict[str, object]]", json.loads(lock.read_text(encoding="utf-8"))["packages"])
    return {
        folder: (str(entry.get("version")), any(entry.get(flag) for flag in ("optional", "dev", "devOptional")))
        for folder, entry in entries.items()
        if folder and not entry.get("link")
    }


def installed_npm_packages(prefix: Path) -> dict[str, str]:
    """Return the npm packages installed under a prefix: folder -> version, from the package.json of each package."""
    packages: dict[str, str] = {}
    for manifest in prefix.glob("node_modules/**/package.json"):
        folder = manifest.parent.relative_to(prefix).as_posix()
        if NPM_PACKAGE_FOLDER.fullmatch(folder):
            packages[folder] = str(json.loads(manifest.read_text(encoding="utf-8")).get("version"))
    return packages


def check_npm_tools(repo: Path, prefix: Path) -> Result:
    """Check that the npm tools hold exactly the packages of their lock; an absent optional package is allowed."""
    locked, installed = locked_npm_packages(repo / "tools/npm/package-lock.json"), installed_npm_packages(prefix)
    changes: list[str] = []
    for folder, (version, may_be_absent) in sorted(locked.items()):
        name = folder.removeprefix("node_modules/")
        if folder not in installed:
            if not may_be_absent:
                changes.append(f"-{name}@{version}")
        elif installed[folder] != version:
            changes.append(f"~{name}@{version}->{installed[folder]}")
    changes += [
        f"+{folder.removeprefix('node_modules/')}@{installed[folder]}"
        for folder in sorted(installed.keys() - locked.keys())
    ]
    if changes:
        return Result(
            "FAIL", "packages npm", "differ from the lock: " + ", ".join(changes)[:DETAIL_LENGTH] + REBUILD_HINT
        )
    return Result("OK", "packages npm", f"{len(installed)} packages as in the lock")


# --- Services ------------------------------------------------------------------------------------------------------


def classify_error(message: str, call: str) -> Result:
    """Turn the error of an MCP call into a result: closed group, refused authentication, or failure."""
    if "is closed" in message:
        return Result("SKIP", call, short(message))
    if re.search(r"\b401\b|unauthori[sz]ed", message, re.IGNORECASE):
        return Result("FAIL", call, "authentication refused (401): check the token of the server, not the image")
    return Result("FAIL", call, short(message))


def list_tools(gateway: str, server: str) -> int:
    """Return the number of tools that a server lists through the gateway (no group needed)."""
    session = mcp_call.Session(gateway, server, HTTP_TIMEOUT_SECONDS)
    try:
        session.request(
            "initialize",
            {
                "protocolVersion": "2025-06-18",
                "capabilities": {},
                "clientInfo": {"name": "check-image", "version": "1"},
            },
        )
        session.notify("notifications/initialized")
        tools = session.request("tools/list").get("tools")
    finally:
        session.close()
    return len(cast("list[object]", tools)) if isinstance(tools, list) else 0


def check_services(
    gateway: str,
    lister: Callable[[str, str], int],
    caller: Callable[[str, str, str, dict[str, object]], tuple[bool, str]],
) -> Iterator[Result]:
    """Check each MCP server: the list of its tools, then one read-only call; the result of the call isn't kept."""
    for server in SERVERS:
        name = f"service {server} tools/list"
        try:
            count = lister(gateway, server)
        except (mcp_call.CallError, OSError, http.client.HTTPException) as error:
            yield classify_error(str(error), name)
            continue
        yield Result("OK" if count else "FAIL", name, f"{count} tools")
        if server not in READ_CALLS:
            continue
        tool, arguments = READ_CALLS[server]
        name = f"service {server} {tool}"
        try:
            is_error, text = caller(gateway, server, tool, arguments)
        except (mcp_call.CallError, OSError, http.client.HTTPException) as error:
            yield classify_error(str(error), name)
            continue
        yield classify_error(text, name) if is_error else Result("OK", name, "answered (result not shown)")


def call_tool(gateway: str, server: str, tool: str, arguments: dict[str, object]) -> tuple[bool, str]:
    """Call one tool through the gateway; return whether it's a tool error, and its text."""
    return mcp_call.call(gateway, server, tool, arguments, HTTP_TIMEOUT_SECONDS)


# --- Main ----------------------------------------------------------------------------------------------------------


def run_checks(arguments: argparse.Namespace, workdir: Path, runner: Runner) -> Iterator[Result]:
    """Run every check, in order."""
    repo = cast("Path", arguments.repo)
    expected = expected_versions(repo)
    yield check_user(os.getuid())
    for version_check in VERSION_CHECKS:
        yield check_version(version_check, expected, runner, workdir)
    for tool, key in DOTNET_TOOLS:
        yield check_dotnet_store(DOTNET_STORE, tool, expected.get(key))
    for tool_check in tool_checks(runtime_assembly(shutil.which("dotnet")), fake_token()):
        yield check_tool(tool_check, workdir / tool_check.name, runner)
    yield check_commands(shutil.which)
    yield check_variables(os.environ)
    yield check_certificates(CA_FOLDER, CA_BUNDLE)
    if arguments.offline:
        yield Result("SKIP", "https", "--offline")
    else:
        yield from check_https(fetch_status, runner, workdir)
    yield check_copied_files(repo, COPIED_FILES)
    yield check_npm_tools(repo, NPM_TOOLS_PREFIX)
    yield from check_python_tools(repo, PYTHON_TOOLS_ROOT)
    if arguments.services:
        yield from check_services(os.environ.get("MCP_GATEWAY_URL", GATEWAY), list_tools, call_tool)
    else:
        yield Result("SKIP", "services", "run with --services in the started agent")


def parse_arguments(argv: Sequence[str]) -> argparse.Namespace:
    """Parse the command line."""
    parser = argparse.ArgumentParser(description="Checks that a rebuilt agent image works.")
    parser.add_argument("--repo", type=Path, default=REPOSITORY, help="clone that gives the expected versions")
    parser.add_argument("--offline", action="store_true", help="skip the HTTPS checks")
    parser.add_argument("--services", action="store_true", help="check the MCP servers through the gateway")
    return parser.parse_args(argv)


def main(argv: Sequence[str], runner: Runner = run_command) -> int:
    """Run the checks, print one line per check and a summary; return 1 when a check fails."""
    arguments = parse_arguments(argv)
    counts = {"OK": 0, "FAIL": 0, "SKIP": 0}
    with tempfile.TemporaryDirectory(prefix="check-image-") as workdir:
        for result in run_checks(arguments, Path(workdir), runner):
            counts[result.status] += 1
            print(result.line(), flush=True)
    print(f"\n{counts['OK']} OK, {counts['FAIL']} FAIL, {counts['SKIP']} SKIP")
    return 1 if counts["FAIL"] else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
