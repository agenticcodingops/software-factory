"""Read every `az` command line out of the product's Python source."""

import ast
from pathlib import Path

TOOLS = Path(__file__).resolve().parents[1]
SOURCES = (TOOLS.parent / "bootstrap/bootstrap.py", *sorted(TOOLS.glob("*.py")), *sorted((TOOLS / "sfwf").glob("*.py")))
VALUE = "<value>"


class _Scan(ast.NodeVisitor):
    def __init__(self):
        self.functions, self.found, self.transports, self.handled = [], [], [], set()

    def visit_FunctionDef(self, node):
        self.functions.append(node)
        self.generic_visit(node)
        self.functions.pop()

    def words(self, node):
        """The words one argument adds; a value that is only known at run time is VALUE."""
        if isinstance(node, ast.Constant):
            return [str(node.value)]
        if not isinstance(node, ast.Starred):
            return [VALUE]
        return self.spread(node.value)

    def spread(self, node):
        if isinstance(node, (ast.List, ast.Tuple)):
            return [word for item in node.elts for word in self.words(item)]
        if isinstance(node, ast.IfExp):
            return self.spread(node.body) + self.spread(node.orelse)
        if isinstance(node, (ast.ListComp, ast.GeneratorExp)):
            return self.words(node.elt)
        if isinstance(node, ast.Name):
            # Every value the enclosing function gives the name, so that a conditional option is checked too.
            values = [n.value for n in ast.walk(self.functions[-1])
                      if isinstance(n, (ast.Assign, ast.AugAssign))
                      for target in (n.targets if isinstance(n, ast.Assign) else [n.target])
                      if isinstance(target, ast.Name) and target.id == node.id]
            if values:
                return [word for value in values for word in self.spread(value)]
        raise ValueError(f"line {node.lineno}: write the az command so that azure_cli_calls.py can read it")

    def add(self, node, items):
        own = self.functions[-1].args.vararg if self.functions else None
        if own and items and isinstance(items[0], ast.Starred) and isinstance(items[0].value, ast.Name) and items[0].value.id == own.arg:
            # The transport itself: its callers are read one by one. Only the options that it adds are kept here.
            self.transports.append((node.lineno, [word for item in items[1:] for word in self.words(item)]))
        else:
            self.found.append((node.lineno, [word for item in items for word in self.words(item)]))

    def visit_Call(self, node):
        name = node.func.id if isinstance(node.func, ast.Name) else node.func.attr if isinstance(node.func, ast.Attribute) else None
        if name == "az":
            self.handled.add(id(node.func))
            self.add(node, node.args)
        elif name == "run" and node.args and isinstance(node.args[0], ast.Constant) and node.args[0].value == "az":
            self.add(node, node.args[1:])
        self.generic_visit(node)

    def visit_List(self, node):
        if node.elts and isinstance(node.elts[0], ast.Constant) and node.elts[0].value == "az":
            self.add(node, node.elts[1:])
        self.generic_visit(node)

    def visit_Attribute(self, node):
        if node.attr == "az" and id(node) not in self.handled:
            raise ValueError(f"line {node.lineno}: call az directly, so that azure_cli_calls.py can read the command")
        self.generic_visit(node)


def calls(source):
    """[(line, words)] for every az command in Python source, and the options its transports add."""
    scan = _Scan()
    scan.visit(ast.parse(source))
    return scan.found, scan.transports
