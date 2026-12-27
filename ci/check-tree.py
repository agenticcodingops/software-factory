#!/usr/bin/env python3
"""Check LF, JSON syntax, portable script commands and relative links in the public tree."""

import ast
import functools
import json
import re
from pathlib import Path
import sys
from urllib.parse import unquote

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "hosting/paperclip-hermes/tools"))
from repo_files import files

FENCE = re.compile(r"\s*(?:>\s*)*(`{3,}|~{3,})")


def prose(path):
    """The lines of a Markdown file, with an empty line for each line of a code block."""
    lines, fence = [], ""
    for line in path.read_text(encoding="utf-8").splitlines():
        mark = FENCE.match(line)
        inside = bool(fence)
        if mark and not fence:
            fence = mark[1]
        elif mark and mark[1].startswith(fence) and not line[mark.end():].strip():
            fence = ""
        lines.append("" if inside or mark else line)
    return lines


@functools.cache
def anchors(path):
    """The names that GitHub gives to the headings of a Markdown file."""
    seen, found = {}, set()
    for line in prose(path):
        if heading := re.match(r"#{1,6}\s+(.*?)\s*#*$", line):
            text = re.sub(r"\[([^\]]*)\]\([^)]*\)", r"\1", heading[1])
            name = re.sub(r"[^\w\- ]", "", text.lower()).replace(" ", "-")
            count = seen[name] = seen.get(name, -1) + 1
            found.add(f"{name}-{count}" if count else name)
    return found


def broken_links(path):
    for number, line in enumerate(prose(path), 1):
        line = re.sub(r"`[^`]*`", "", line)
        for link in re.findall(r"\]\(<?([^)\s>]+)", line) + re.findall(r"^\s*\[[^\]]+\]:\s*<?([^\s>]+)", line):
            if re.match(r"[a-z]+:", link):
                continue
            name, _, anchor = link.partition("#")
            name, anchor = unquote(name.partition("?")[0]), unquote(anchor)
            target = path.parent / name if name else path
            if not target.exists() or (anchor and target.suffix == ".md" and anchor not in anchors(target.resolve())):
                yield number, link


errors = 0
for path in files(Path.cwd()):
    if path.is_symlink():
        continue
    data = path.read_bytes()
    if b"\0" in data:
        continue
    if b"\r" in data:
        print(f"{path.relative_to(Path.cwd())}: CR found; use LF line endings")
        errors += 1
    # Shell commands (including quoted/absolute executables) and Python argv
    # calls must work on runners without the optional ripgrep executable.
    invocation = re.compile(rb"(?<![\w./-])(?:/[\w./-]+/)?[\"']?rg[\"']?(?=[\s,;\]|&)]|$)(?!\s*=)")
    lines = []
    if path.suffix == ".py":
        for node in ast.walk(ast.parse(data, filename=str(path))):
            if not isinstance(node, ast.Call) or not node.args:
                continue
            name = node.func.attr if isinstance(node.func, ast.Attribute) else getattr(node.func, "id", "")
            if name not in {"run", "Popen", "call", "check_call", "check_output", "system", "getoutput", "getstatusoutput", "execvp", "execvpe"}:
                continue
            argument = node.args[0]
            if isinstance(argument, (ast.List, ast.Tuple)) and argument.elts:
                argument = argument.elts[0]
            if isinstance(argument, ast.Constant) and isinstance(argument.value, str) and invocation.search(argument.value.encode()):
                lines.append(node.lineno)
    elif path.suffix in {".sh", ".bats"} or data.startswith(b"#!"):
        lines = [number for number, line in enumerate(data.splitlines(), 1)
                 if not line.lstrip().startswith(b"#") and invocation.search(line)]
    for number in lines:
        print(f"{path.relative_to(Path.cwd())}:{number}: ripgrep invocation forbidden; use grep -E or grep -F")
        errors += 1
    if path.suffix == ".md":
        for number, link in broken_links(path):
            print(f"{path.relative_to(Path.cwd())}:{number}: link to a file or heading that does not exist: {link}")
            errors += 1
    if path.suffix == ".json":
        try:
            json.loads(data)
        except (ValueError, UnicodeDecodeError) as exc:
            print(f"{path.relative_to(Path.cwd())}: invalid JSON: {exc}")
            errors += 1
print(f"tree hygiene: {errors} finding(s)")
raise SystemExit(int(errors != 0))
