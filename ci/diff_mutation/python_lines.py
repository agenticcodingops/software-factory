"""Find the changed lines of Python code that a mutant should touch, and the lines that a test run proves.

A line counts when it holds code that does something. These do not: a comment, a blank line, a docstring, a type hint, a line
with only brackets or a keyword such as "return (", "else:", "try:" and "finally:", and the name and the parameter names of a
function. A default of a parameter does count.
"""

import ast
from bisect import bisect_left
from collections import Counter
from dataclasses import dataclass
import difflib
import io
import keyword
import tokenize

DEFINITIONS = (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)
VALUES = {"True", "False", "None"}  # keywords for Python, but a value for a reader
BRANCHES = (ast.If, ast.For, ast.AsyncFor, ast.While, ast.ExceptHandler, ast.match_case)  # the block below may not run
EMPTY = {"else", "try", "finally"}  # the lines below them hold the code
SKIPPED = {tokenize.COMMENT, tokenize.NL, tokenize.INDENT, tokenize.DEDENT, tokenize.NEWLINE, tokenize.ENDMARKER}


@dataclass
class Statement:
    """A statement without the block below it, however many lines it takes."""
    first: int
    key: tuple  # how deep it stands, and its code
    lines: dict  # line: its code
    counted: set  # the lines that hold code that does something


def _marks(text, tree, tokens):
    """Return the numbers of the tokens that are no code, and of those that only name something."""
    source = io.StringIO(text).readlines()
    places = [token.start for token in tokens]

    def at(line, column):
        # ast counts bytes, and tokenize counts characters.
        return bisect_left(places, (line, len(source[line - 1].encode("utf-8")[:column].decode("utf-8"))))

    def span(node):
        return range(at(node.lineno, node.col_offset), at(node.end_lineno, node.end_col_offset))

    ignored, names = set(), set()
    for node in ast.walk(tree):
        if isinstance(node, (ast.Module, *DEFINITIONS)) and ast.get_docstring(node, clean=False) is not None:
            ignored.update(span(node.body[0]))
        if isinstance(node, ast.arg) and node.annotation:
            ignored.update(span(node)[1:])
        elif isinstance(node, ast.AnnAssign):
            ignored.update(range(span(node.target).stop, span(node.annotation).stop) if node.value else span(node))
        elif isinstance(node, ast.ClassDef):
            start = span(node).start
            names.update((start, start + 1))
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            if node.returns:
                ignored.update(span(node.returns))
            body = node.body[0]
            end = min(span(part).start for part in (body, *getattr(body, "decorator_list", ())))
            names.update(range(span(node).start, end))
            for default in (*node.args.defaults, *filter(None, node.args.kw_defaults)):
                names.difference_update(span(default))
            for decorator in node.decorator_list:
                # mutmut mutates below these two, and only these.
                if isinstance(decorator, ast.Name) and decorator.id in ("staticmethod", "classmethod"):
                    names.update(span(decorator))
    return ignored, names


def _is_word(token):
    return token.type == tokenize.NAME and keyword.iskeyword(token.string) and token.string not in VALUES


def _acts(token):
    return token.string == "..." or token.type != tokenize.OP and not _is_word(token)


def statements(text, tree):
    """Return every statement of a file. The tree must still have its docstrings."""
    tokens = list(tokenize.generate_tokens(io.StringIO(text).readline))
    ignored, names = _marks(text, tree, tokens)
    found, current, depth = [], [], 0
    for number, token in enumerate(tokens):
        depth += (token.type == tokenize.INDENT) - (token.type == tokenize.DEDENT)
        if token.type not in SKIPPED and number not in ignored and token.string != "->":
            current.append((token, number in names))
        if token.type == tokenize.NEWLINE and current:
            lines, counted = {}, set()
            for part, name in current:
                # A string over several lines is one token.
                for line, content in enumerate(part.string.split("\n"), part.start[0]):
                    lines.setdefault(line, []).append(content)
                    if _acts(part) and not name:
                        counted.add(line)
            if len(lines) == 1 and {part.string for part, name in current if _is_word(part) and not name} - EMPTY:
                counted.update(lines)  # such as "return" or "pass"
            found.append(Statement(current[0][0].start[0], (depth, *(part.string for part, _ in current)),
                                   {line: (depth, *content) for line, content in lines.items()}, counted))
            current = []
    return found


def changed(before, after):
    """Return the lines that count of the statements that are new or different. It names no removed line."""
    result = set()
    matcher = difflib.SequenceMatcher(None, [old.key for old in before], [new.key for new in after], autojunk=False)
    for kind, first, last, start, end in matcher.get_opcodes():
        if kind == "equal":
            continue
        known = Counter(line for old in before[first:last] for line in old.lines.values())
        for new in after[start:end]:
            fresh = set()
            for line, content in new.lines.items():
                if known[content]:
                    known[content] -= 1
                else:
                    fresh.add(line)
            # A part that went, or a new bracket, shows on no line of its own. The whole statement is then the change.
            result |= fresh & new.counted or new.counted
    return result


def run(text, recorded, traced, dropped):
    """Return the lines of a file that surely ran.

    recorded holds the lines that ran, traced all lines that Python can report, and dropped those with code that Python
    leaves out. In doubt, a line did not run.
    """
    tree, result = ast.parse(text), set()
    for statement in statements(text, tree):
        if recorded & statement.lines.keys():
            # Python reports no event for some lines of a longer statement, such as one with only a string.
            result |= {line for line in statement.lines if line in recorded or line not in traced}
    source = io.StringIO(text).readlines()
    for node in ast.walk(tree):
        if isinstance(node, (ast.Global, ast.Nonlocal)):
            result.update(range(node.lineno, node.end_lineno + 1))  # Python never runs it, it only reads it
        if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, *BRANCHES)):
            continue
        first, last = node.body[0], node.body[-1].end_lineno
        # "if a: b()" and "def f(): b()" are one line. It runs without b(), so its record proves nothing about b().
        joined = source[first.lineno - 1].encode("utf-8")[:first.col_offset].strip()
        if joined:
            result.difference_update(range(first.lineno, last + 1))
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and (joined or recorded.isdisjoint(range(first.lineno, last + 1))):
            # An import runs the first lines of a function, with its defaults. Only a call runs the function.
            result.difference_update(range(node.lineno, first.lineno))
    return result - dropped
