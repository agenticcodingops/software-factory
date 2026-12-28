"""Find the changed lines of Python code that a mutant should touch, the lines that a test run proves, and removed code that
leaves no line.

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
from itertools import chain, pairwise
import keyword
import tokenize

DEFINITIONS = (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)
VALUES = {"True", "False", "None"}  # keywords for Python, but a value for a reader
FUNCTIONS = (ast.FunctionDef, ast.AsyncFunctionDef)
LONE = ("staticmethod", "classmethod")  # mutmut looks into a function with one of these, when it has no other decorator
SKIPPED_CALLS = ("isinstance", "len")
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
                if isinstance(decorator, ast.Name) and decorator.id in LONE:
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


def _is_plain(node):
    """Say whether this is a plain name, number or string. mutmut skips any other default."""
    return isinstance(node, (ast.Name, ast.JoinedStr)) or isinstance(node, ast.Constant) and node.value is not ...


def _plain_parts(default):
    """Return the plain names, numbers and strings inside a default that mutmut skips."""
    whole = ast.parse(default, mode="eval").body
    return set() if _is_plain(whole) else {ast.unparse(node) for node in ast.walk(whole) if _is_plain(node)}


class _Parts(ast.NodeVisitor):
    """What the definitions of one function have that no mutant changes, each part with its place: the function or class around it.

    Of the code after the change, it leaves out the functions that mutmut skips: the gate names each of those as a whole.
    """

    def __init__(self, name, nodes, after):
        self.unit, self.after = name, after
        self.places = set()  # ("class" or "function", its name)
        self.decorators = {}  # place: (whether mutmut looks into it, its decorators) of each definition, but not for the function itself
        self.defaults = {}  # (place, parameter): the code of each default, or None
        self.calls = []  # (place, whether mutmut skips the function around it, (what the call asks about, its code))
        for node in nodes:
            self.place, self.closed = None, False
            self.visit(node)

    def _definition(self, node):
        outer, is_class = (self.place, self.closed), isinstance(node, ast.ClassDef)
        self.place = "class" if is_class else "function", f"{self.place[1]}.{node.name}" if self.place else self.unit
        decorators = tuple(map(ast.unparse, node.decorator_list))
        is_open = is_class or not decorators or len(decorators) == 1 and decorators[0] in LONE
        if outer[0]:
            self.decorators.setdefault(self.place, []).append((is_open, decorators))
        self.closed = self.closed or not is_open
        if not (self.closed and self.after):
            self.places.add(self.place)
            if not is_class:
                self._parameters(node.args)
            for child in node.body:
                self.visit(child)
        self.place, self.closed = outer

    visit_FunctionDef = visit_AsyncFunctionDef = visit_ClassDef = _definition

    def visit_Lambda(self, node):
        self._parameters(node.args)
        self.visit(node.body)

    def _parameters(self, node):
        names = [*node.posonlyargs, *node.args]
        defaults = [None] * (len(names) - len(node.defaults)) + node.defaults
        for name, default in zip([*names, *node.kwonlyargs], [*defaults, *node.kw_defaults], strict=True):
            self.defaults.setdefault((self.place, name.arg), []).append(default and ast.unparse(default))

    def visit_Call(self, node):
        if isinstance(node.func, ast.Name) and node.func.id in SKIPPED_CALLS:
            subject = ast.unparse(ast.Call(node.func, node.args[:1], [] if node.args else node.keywords))
            self.calls.append((self.place, self.closed, (subject, ast.unparse(node))))
        else:
            self.generic_visit(node)


def _difference(old, new):
    old, new = Counter(old), Counter(new)
    return list((old - new).elements()), list((new - old).elements())


def losses(name, before, after):
    """Return what a function lost although no mutant shows it: (its place, what went, all such code there before and after).

    before and after are the definitions with this name. A part that went together with the function, the class or the parameter
    that had it is no loss, and neither is a call of a function that mutmut could mutate: mutmut_plan.py compares those.
    The code is for the key: definitions can share a name, so the part that went does not say from which of them it went.
    """
    old, new, found = _Parts(name, before, False), _Parts(name, after, True), []
    for (place, parameter), defaults in new.defaults.items():
        known = old.defaults.get((place, parameter), [])
        gone, added = _difference(known, defaults)
        # Several definitions can share a name, and lambdas have none. So a default takes the place of any other one.
        given = [sorted((default is not None for default in side), reverse=True) for side in (gone, added)]
        # A plain value is a loss only when it was a part of the old default. The gate judges the line of any other new value.
        parts = set().union(*map(_plain_parts, filter(None, gone)))
        if any(now < was for was, now in zip(*given)) or parts.intersection(added):
            found.append((place, f"the default of {parameter} was removed or lost a part", (known, defaults)))
    for place, decorators in new.decorators.items():
        known = old.decorators.get(place, [])
        gone, added = _difference(known, decorators)
        lost, fresh = _difference(*(chain.from_iterable(names for _, names in side) for side in (gone, added)))
        # The gate lists the line of a new or changed decorator of a class, so that one takes the place of an old one.
        if len(lost) > (len(fresh) if place[0] == "class" else 0) and any(is_open for is_open, _ in added):
            found.append((place, "a decorator was removed", (known, decorators)))
    calls = [call for call in old.calls if call[0] in new.places]
    gone, added = _difference((code for *_, code in calls), (code for *_, code in new.calls))
    lost, _ = _difference(*((subject for subject, _ in side) for side in (gone, added)))
    # A call can go in the same change that lets mutmut into its function. mutmut skipped that function before, with the call.
    # Name only the definitions that have fewer of the lost calls than before, not another one with the same call.
    fewer, _ = _difference(((place, subject) for place, _, (subject, _) in calls), ((place, subject) for place, _, (subject, _) in new.calls))
    for place in dict.fromkeys(place for place, closed, (subject, _) in calls if closed and subject in lost and (place, subject) in fewer):
        found.append((place, "an isinstance() or len() call was removed", ([code for *_, code in calls], [code for *_, code in new.calls])))
    return found


def _idle(statement):
    """Say whether a statement does nothing: "pass", a string or "..." alone, "global", or a type hint without a value."""
    return (isinstance(statement, (ast.Pass, ast.Global, ast.Nonlocal))
            or isinstance(statement, ast.Expr) and isinstance(statement.value, ast.Constant)
            or isinstance(statement, ast.AnnAssign) and statement.value is None and bool(statement.simple))


def _after_other_code(text, tree):
    """Return the statements that start on a line after other code, which can stop or pass before it gets to them.

    These are "b()" in "a(); b()", in "with a: b()" and in "def f(): b()". Before them, "try:", "else:" and "finally:" are no
    code. A statement that does nothing is only named where its block may not run, as in "if a: pass".
    """
    source, found = io.StringIO(text).readlines(), []
    for node in ast.walk(tree):
        for name, block in ast.iter_fields(node):
            if not isinstance(block, list) or not block or not isinstance(block[0], ast.stmt):
                continue
            first = block[0]
            if (name == "body" and not isinstance(node, (ast.Try, ast.TryStar)) and (isinstance(node, (*FUNCTIONS, *BRANCHES)) or not _idle(first))
                    and source[first.lineno - 1].encode("utf-8")[:first.col_offset].strip()):
                found.append(first)
            found += [after for before, after in pairwise(block) if before.end_lineno == after.lineno and not _idle(after)]
    return found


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
    for node in ast.walk(tree):
        if isinstance(node, (ast.Global, ast.Nonlocal)):
            result.update(range(node.lineno, node.end_lineno + 1))  # Python never runs it, it only reads it
    later = _after_other_code(text, tree)
    for statement in later:
        # The record of its first line is that of the code before it. Only a later line of its own shows that it ran.
        if recorded.isdisjoint(range(statement.lineno + 1, statement.end_lineno + 1)):
            result.difference_update(range(statement.lineno, statement.end_lineno + 1))
    for node in ast.walk(tree):
        if isinstance(node, FUNCTIONS):
            first = node.body[0]
            # An import runs the first lines of a function, with its defaults. Only a call runs the function.
            if recorded.isdisjoint(range(first.lineno + (first in later), node.body[-1].end_lineno + 1)):
                result.difference_update(range(node.lineno, first.lineno))
    return result - dropped
