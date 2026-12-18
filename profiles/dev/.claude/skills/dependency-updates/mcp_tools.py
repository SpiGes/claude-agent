r"""Lists the MCP tools declared in an unpacked wheel, with their readOnlyHint, without importing the package.

Usage: python3 -I mcp_tools.py <unpacked wheel folder>

Every function decorated with `<something>.tool(...)` or `<something>.tool` is printed as
`<module>\t<tool name>\t<RO|RW|?>`, sorted:
- the tool name is the `name=` argument of the decorator when it's a string literal, else the function name
- RO / RW: `readOnlyHint` is true / false in the `annotations=` argument (dict or ToolAnnotations(...)); `?` when
  the decorator doesn't set it

A tool registered by a call (`<something>.add_tool(...)`) can't be read this way: each call is reported on stderr
with its module and line, to be checked by hand.

The names are the ones declared in the code: a server can add a prefix when it mounts a sub-server (e.g.
mcp-atlassian prefixes `jira_` and `confluence_`). The output of two versions is compared with `diff`; only the
differences are then checked against the policies of the gateway.
"""

import ast
import sys
from pathlib import Path

EXPECTED_ARGUMENTS = 2


def _read_only_hint(annotations: ast.expr) -> str:
    if isinstance(annotations, ast.Dict):
        for key, value in zip(annotations.keys, annotations.values, strict=True):
            if isinstance(key, ast.Constant) and key.value == "readOnlyHint" and isinstance(value, ast.Constant):
                return "RO" if value.value else "RW"
    if isinstance(annotations, ast.Call):
        for keyword in annotations.keywords:
            if keyword.arg == "readOnlyHint" and isinstance(keyword.value, ast.Constant):
                return "RO" if keyword.value.value else "RW"
    return "?"


def _tool_line(module: str, function: ast.FunctionDef | ast.AsyncFunctionDef, decorator: ast.expr) -> str | None:
    if isinstance(decorator, ast.Attribute) and decorator.attr == "tool":
        return f"{module}\t{function.name}\t?"
    if not (isinstance(decorator, ast.Call) and isinstance(decorator.func, ast.Attribute)):
        return None
    if decorator.func.attr != "tool":
        return None
    name, hint = function.name, "?"
    for keyword in decorator.keywords:
        if keyword.arg == "name" and isinstance(keyword.value, ast.Constant):
            name = str(keyword.value.value)
        elif keyword.arg == "annotations":
            hint = _read_only_hint(keyword.value)
    return f"{module}\t{name}\t{hint}"


def _tools(path: Path, root: Path) -> list[str]:
    try:
        tree = ast.parse(path.read_text(encoding="utf-8"))
    except (SyntaxError, UnicodeDecodeError):
        return []
    module = ".".join(path.relative_to(root).with_suffix("").parts)
    lines: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == "add_tool":
            print(f"warning: {module}:{node.lineno}: add_tool() call, check by hand", file=sys.stderr)
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            lines.extend(
                line for decorator in node.decorator_list if (line := _tool_line(module, node, decorator)) is not None
            )
    return lines


def main() -> int:
    """Print the tools of the unpacked wheel given as argument."""
    if len(sys.argv) != EXPECTED_ARGUMENTS:
        print(__doc__, file=sys.stderr)
        return 2
    root = Path(sys.argv[1])
    lines = [line for path in sorted(root.rglob("*.py")) for line in _tools(path, root)]
    print("\n".join(sorted(lines)))
    return 0


if __name__ == "__main__":
    sys.exit(main())
